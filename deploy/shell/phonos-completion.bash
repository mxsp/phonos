# bash completion for the in-container `phonos` command
_phonos() {
  local cur prev
  cur="${COMP_WORDS[COMP_CWORD]}"
  prev="${COMP_WORDS[COMP_CWORD-1]}"
  if [ "$COMP_CWORD" -eq 1 ]; then
    COMPREPLY=($(compgen -W "$(phonos _commands 2>/dev/null)" -- "$cur"))
  elif [ "$COMP_CWORD" -eq 2 ] && { [ "$prev" = call ] || [ "$prev" = describe ]; }; then
    COMPREPLY=($(compgen -W "$(phonos _endpoints 2>/dev/null)" -- "$cur"))
  elif [ "$COMP_CWORD" -eq 2 ] && { [ "$prev" = model ] || [ "$prev" = deploy ]; }; then
    COMPREPLY=($(compgen -W "$(phonos _models 2>/dev/null)" -- "$cur"))
  elif [ "$COMP_CWORD" -eq 2 ] && [[ " get post put patch delete download " == *" $prev "* ]]; then
    COMPREPLY=($(compgen -W "$(phonos _paths 2>/dev/null)" -- "$cur"))
  else
    COMPREPLY=($(compgen -f -- "$cur"))
  fi
}
complete -F _phonos phonos p
