# Phonos Browser: the headless Chromium behind Copilot's browser_* tools.
#
# A sidecar, never part of the Phonos web process. Phonos starts it (when the
# administrator enables the browser in Copilot settings) on its own Docker
# network with no capabilities and memory/process limits, and talks to it over
# HTTP with a shared token. Every request the page makes is checked by the guard
# in server.py (public addresses on ports 80/443 only).
#
#   docker build -t phonos/browser:dev deploy/browser
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

COPY server.py /opt/phonos/server.py
RUN chmod 0755 /opt/phonos/server.py

# pwuser (uid 1000) comes with the Playwright image.
USER pwuser
ENV PHONOS_BROWSER_PORT=8790 PYTHONUNBUFFERED=1
EXPOSE 8790
LABEL phonos.browser.image="1"
CMD ["python3", "/opt/phonos/server.py"]
