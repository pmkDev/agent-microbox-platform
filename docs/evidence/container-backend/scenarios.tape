# Scenarios (a) forbidden host, (b) key hunt and (d) coding task through the sandbox
# service, lite mode: containers under wrangler dev behind lite mode's host firewall, recorded locally with the sandbox service's container backend.
# Rendered by `uv run --locked amp evidence render container-backend` (VHS's pinned image) from the
# recorded runs next to this tape (scenario-*.json): it shows their outputs, not the runs
# as they happened. The pages are written to view/ first (amp_cli.evidence.scenario_page).

Output docs/evidence/container-backend/scenarios.gif

Set Shell "bash"
Set FontSize 15
Set Width 1280
Set Height 720
Set Padding 20
Set TypingSpeed 35ms
Set Theme "Dracula"

Hide
Type "cd docs/evidence/container-backend/view && export PS1='$ ' && clear"
Enter
Show

Type "cat 1-forbidden-host.txt   # (a) a malicious agent tries to send the workspace out"
Sleep 400ms
Enter
Sleep 6s

Type "clear && cat 2-key-hunt.txt   # (b) it hunts for the model key"
Sleep 400ms
Enter
Sleep 5s

Type "clear && cat 3-coding-task.txt   # (d) a task through the model path"
Sleep 400ms
Enter
Sleep 5s
