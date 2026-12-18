# Phonos Sandbox: where Copilot runs the code it writes (run_python, run_command, python_session).
#
# Unlike the Phonos Shell (the admin's own terminal), this container is built for
# untrusted, model-written code:
#   * scientific Python preinstalled (numpy, pandas, scipy, matplotlib, biopython, rdkit, …),
#   * started by Phonos with no network, no Phonos credentials, a read-only root
#     filesystem, all capabilities dropped and CPU/memory/process limits
#     (see phonos_app/helpers/sandbox_container.py),
#   * the only writable places are the workspace volume (/home/phonos) and /tmp.
# Phonos builds this image itself the first time Copilot runs code; nothing to pull.
#
#   docker build -t phonos/sandbox:dev deploy/sandbox
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends tini bash coreutils procps less jq file \
      libxrender1 libxext6 libexpat1 xtb g++ \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -s /bin/bash phonos

COPY requirements.txt /opt/phonos/requirements.txt
RUN pip install --no-cache-dir -r /opt/phonos/requirements.txt

# RNA secondary structure (guide/sgRNA folding, MFE, base-pair probabilities, co-folding): ViennaRNA's Python
# module (`import RNA`; RNA.fold, RNA.fold_compound, RNA.cofold, ...). The wheel ships the library only, not
# the RNAfold command-line tools, and bookworm has no vienna-rna package. Licence: free for research,
# education and commercial use if not redistributed for a fee, with credit (see the wheel's COPYING).
# Its own layer after the scientific stack so the cached layers above are reused.
USER root
RUN pip install --no-cache-dir "ViennaRNA>=2.6,<3"

COPY repl.py /opt/phonos/repl.py
RUN chmod 0755 /opt/phonos/repl.py && mkdir -p /home/phonos/copilot && chown -R phonos:phonos /home/phonos

USER phonos
WORKDIR /home/phonos/copilot
ENV HOME=/home/phonos LANG=C.UTF-8 MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1

LABEL phonos.sandbox.image="1"
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sleep", "infinity"]
