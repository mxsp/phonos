# Phonos Shell — the small Linux box behind the terminal drawer at the bottom of the Phonos UI.
#
# Alpine + bash + python3 (stdlib only) + curl/jq. The `phonos` command inside talks to the
# Phonos API as the user who opened the terminal, so every Phonos function is one command away.
# Phonos builds this image itself the first time someone opens the terminal; nothing to pull.
#
#   docker build -t phonos/shell:1 deploy/shell
FROM alpine:3.20

RUN apk add --no-cache bash bash-completion python3 curl jq less nano ca-certificates coreutils tini \
 && adduser -D -u 1000 -s /bin/bash phonos

COPY phonos /usr/local/bin/phonos
COPY bashrc /etc/phonos-shell.bashrc
COPY phonos-completion.bash /usr/share/bash-completion/completions/phonos
RUN chmod 0755 /usr/local/bin/phonos \
 && echo '[ -f /etc/phonos-shell.bashrc ] && . /etc/phonos-shell.bashrc' >> /etc/bash/bashrc

USER phonos
WORKDIR /home/phonos
ENV HOME=/home/phonos TERM=xterm-256color LANG=C.UTF-8

LABEL phonos.shell.image="1"
# Idle keeper: the terminal attaches with `docker exec`, so PID 1 only has to stay alive.
ENTRYPOINT ["/sbin/tini", "--"]
CMD ["sleep", "infinity"]
