# ./setup in lite mode with monitoring on a fresh GitHub-hosted runner (block 1): the log
# of t2-setup's first ./setup, replayed line by line. Rendered by
# `uv run --locked amp evidence render setup --setup-log <log>`, which writes the log
# (colour codes removed, the home directory as ~) and a small replay script to view/ first;
# t2-setup renders it from its own run. The pacing is the replay's, not the run's: the run
# took minutes.

Output docs/evidence/setup/setup.gif

Set Shell "bash"
Set FontSize 14
Set Width 1280
Set Height 800
Set Padding 20
Set TypingSpeed 35ms
Set Theme "Dracula"

Hide
Type "cd docs/evidence/setup/view && export PS1='$ ' && clear"
Enter
Show

Type "./replay setup.log   # ./setup --non-interactive --mode lite, as it ran"
Sleep 400ms
Enter
# About 20 steps at 0.5 s each, then the summary stays on screen.
Sleep 25s
