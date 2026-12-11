"""A small MCP server over stdio (JSON-RPC 2.0, one message per line) without dependencies.

It implements what a tool server needs: ``initialize``, ``ping``, ``tools/list`` and ``tools/call``.
Tool handlers take the argument dict and return a dict; a ``ToolFailure`` becomes a tool result with
``isError`` so the model can correct itself.  Images go into ``_images`` as PNG/SVG bytes.

Anything a library prints goes to stderr: stdout carries the protocol only.
"""

from __future__ import annotations

import base64
import json
import math
import os
import sys
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE = 64 * 1024 * 1024


class ToolFailure(Exception):
    """A problem the caller can fix (bad SMILES, missing column, too few values …)."""


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    handler: Callable[[dict], dict]
    group: str = ""
    title: str = ""
    meta: dict = field(default_factory=dict)

    def listing(self) -> dict:
        item = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.schema,
            # Every bundled tool only computes: no writes, no network, same answer every time.
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                            "openWorldHint": False},
        }
        if self.title:
            item["title"] = self.title
        return item


def obj(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties or {}, "required": required or []}


def _finite(value: Any) -> Any:
    """JSON has no NaN/Infinity, and NumPy scalars are not JSON types."""
    if isinstance(value, dict):
        return {str(k): _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_finite(v) for v in value]
    if hasattr(value, "tolist") and not isinstance(value, (str, bytes)):
        return _finite(value.tolist())
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


class Server:
    def __init__(self, name: str, version: str, instructions: str = ""):
        self.name = name
        self.version = version
        self.instructions = instructions
        self.tools: dict[str, Tool] = {}

    def tool(self, name: str, description: str, schema: dict | None = None, *, group: str = "", title: str = ""):
        def register(fn: Callable[[dict], dict]):
            self.tools[name] = Tool(name, description, schema or obj(), fn, group, title)
            return fn
        return register

    # -- calling ----------------------------------------------------------
    def call(self, name: str, arguments: dict | None) -> dict:
        """Run a tool in this process and return the MCP ``tools/call`` result."""
        tool = self.tools.get(name)
        if tool is None:
            return self._failure(f"Unknown tool: {name}")
        arguments = arguments if isinstance(arguments, dict) else {}
        missing = [key for key in tool.schema.get("required") or [] if arguments.get(key) in (None, "", [])]
        if missing:
            return self._failure("Missing parameter(s): " + ", ".join(missing))
        try:
            result = tool.handler(arguments)
        except ToolFailure as exc:
            return self._failure(str(exc))
        except RecursionError:
            return self._failure("The input is too deeply nested.")
        except MemoryError:
            return self._failure("The input needs more memory than this server may use. Work on a smaller set.")
        except Exception as exc:  # noqa: BLE001 - a library error is an answer, not a crash
            traceback.print_exc(file=sys.stderr)
            return self._failure(f"{type(exc).__name__}: {exc}")
        return self._success(result)

    @staticmethod
    def _failure(message: str) -> dict:
        return {"content": [{"type": "text", "text": message[:4000]}], "isError": True}

    @staticmethod
    def _success(result: dict) -> dict:
        result = dict(result or {})
        images = result.pop("_images", None) or []
        data = _finite(result)
        content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, allow_nan=False, default=str)}]
        for image in images:
            if isinstance(image, (bytes, bytearray)):
                content.append({"type": "image", "data": base64.b64encode(bytes(image)).decode("ascii"),
                                "mimeType": "image/png"})
        return {"content": content, "structuredContent": data, "isError": False}

    # -- protocol ----------------------------------------------------------
    def handle(self, message: dict) -> dict | None:
        """One JSON-RPC message in, the reply (or ``None`` for a notification) out."""
        method = message.get("method")
        ident = message.get("id")
        if method is None or ident is None:
            return None
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            wanted = params.get("protocolVersion")
            return self._reply(ident, {
                "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
                "instructions": self.instructions,
            })
        if method == "ping":
            return self._reply(ident, {})
        if method == "tools/list":
            return self._reply(ident, {"tools": [tool.listing() for tool in self.tools.values()]})
        if method == "tools/call":
            return self._reply(ident, self.call(str(params.get("name") or ""), params.get("arguments")))
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    @staticmethod
    def _reply(ident, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def run_stdio(self) -> None:
        """Serve until stdin closes."""
        # Keep the real stdout for the protocol and point fd 1 at stderr, so that a print() in a C or
        # Python library cannot corrupt the stream.
        wire = os.fdopen(os.dup(1), "wb", buffering=0)
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        _limit_memory()
        source = sys.stdin.buffer
        while True:
            line = source.readline(MAX_LINE)
            if not line:
                return
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                reply: Any = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            else:
                if isinstance(message, list):
                    replies = [r for r in (self.handle(m) for m in message if isinstance(m, dict)) if r]
                    reply = replies or None
                else:
                    reply = self.handle(message) if isinstance(message, dict) else None
            if reply is not None:
                payload = json.dumps(reply, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
                view = memoryview(payload)
                while view:
                    view = view[wire.write(view):]


def _limit_memory() -> None:
    """Cap this process (``PHONOS_MCP_MEMORY_MB``, default 4096; 0 = no cap) so one input cannot eat the host."""
    try:
        import resource

        megabytes = int(os.environ.get("PHONOS_MCP_MEMORY_MB") or 4096)
        if megabytes > 0:
            resource.setrlimit(resource.RLIMIT_AS, (megabytes * 1024 * 1024, resource.RLIM_INFINITY))
    except Exception:  # noqa: BLE001 - Windows has no resource module
        pass


# ---------------------------------------------------------------------------
# shared argument helpers
# ---------------------------------------------------------------------------
def strings(value, name: str, *, limit: int = 5000, required: bool = True) -> list[str]:
    """A list of non-empty strings from a list, or from text with one entry per line."""
    if value is None:
        value = []
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, (list, tuple)):
        raise ToolFailure(f"{name} must be a list of strings.")
    out = [str(item).strip() for item in value if item is not None and str(item).strip()]
    if required and not out:
        raise ToolFailure(f"{name} is empty.")
    if len(out) > limit:
        raise ToolFailure(f"{name} has {len(out)} entries; at most {limit} per call.")
    return out


def numbers(value, name: str, *, minimum: int = 1, limit: int = 200_000) -> list[float]:
    """A list of finite numbers; text entries such as '1.2e-3' are read, blanks and NaN are dropped."""
    if isinstance(value, (int, float)):
        value = [value]
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    if not isinstance(value, (list, tuple)):
        raise ToolFailure(f"{name} must be a list of numbers.")
    out = []
    for item in value:
        if item is None or (isinstance(item, str) and not item.strip()):
            continue
        try:
            number = float(item)
        except (TypeError, ValueError) as exc:
            raise ToolFailure(f"{name} contains {item!r}, which is not a number.") from exc
        if math.isfinite(number):
            out.append(number)
    if len(out) < minimum:
        raise ToolFailure(f"{name} needs at least {minimum} number(s), got {len(out)}.")
    if len(out) > limit:
        raise ToolFailure(f"{name} has more than {limit} values.")
    return out


def pairs(x, y, name_x: str = "x", name_y: str = "y", *, minimum: int = 3) -> tuple[list[float], list[float]]:
    """Two equally long number lists; a row with a blank on either side is dropped as a whole."""
    x = list(x) if isinstance(x, (list, tuple)) else numbers(x, name_x)
    y = list(y) if isinstance(y, (list, tuple)) else numbers(y, name_y)
    if len(x) != len(y):
        raise ToolFailure(f"{name_x} has {len(x)} values but {name_y} has {len(y)}.")
    left, right = [], []
    for a, b in zip(x, y):
        a_list, b_list = numbers([a], name_x, minimum=0), numbers([b], name_y, minimum=0)
        if a_list and b_list:
            left.append(a_list[0])
            right.append(b_list[0])
    if len(left) < minimum:
        raise ToolFailure(f"At least {minimum} complete ({name_x}, {name_y}) pairs are needed, got {len(left)}.")
    return left, right


def whole(value, name: str, default: int, low: int, high: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolFailure(f"{name} must be a whole number.") from exc
    return max(low, min(number, high))


def real(value, name: str, default: float | None = None) -> float | None:
    if value in (None, ""):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolFailure(f"{name} must be a number.") from exc
    if not math.isfinite(number):
        raise ToolFailure(f"{name} must be finite.")
    return number


def sig(value, digits: int = 5):
    """Round to significant digits (results are read by a model: 15 decimals only cost tokens)."""
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    if value == 0:
        return 0.0
    return float(f"{value:.{digits}g}")


def figure_png(fig) -> bytes:
    """A Matplotlib figure as PNG bytes."""
    import io

    out = io.BytesIO()
    fig.savefig(out, format="png", dpi=130, bbox_inches="tight", facecolor="white")
    return out.getvalue()


def new_figure(width: float = 6.4, height: float = 4.2):
    """``(figure, axes)`` on the Agg canvas, without pyplot's global state."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(width, height))
    FigureCanvasAgg(fig)
    axes = fig.add_subplot(111)
    for side in ("top", "right"):
        axes.spines[side].set_visible(False)
    return fig, axes
