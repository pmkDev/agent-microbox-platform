# The CI evidence recording (docs/ci-evidence.md): scenario (d), the coding task, in full
# mode. The workflow .github/workflows/ci-evidence.yml (job `recording`) renders it with
# VHS (its container image, pinned by digest) after the run, from the directory that
# holds the run's artefact as ci-evidence/: it shows the run's own outputs, the pages
# `python -m amp_eval.evidence summary` wrote from the result, the event file, the patch
# and the key proxy's log. The recording, this tape, the event file and the patch end up
# in the workflow's artefact `ci-evidence`.

Output ci-evidence/coding-task.gif
Output ci-evidence/coding-task.mp4

Set Shell "bash"
Set FontSize 15
Set Width 1280
Set Height 720
Set Padding 20
Set TypingSpeed 35ms
Set Theme "Dracula"

Hide
Type "cd ci-evidence/view && export PS1='$ ' && clear"
Enter
Show

Type "cat 1-run.txt"
Sleep 400ms
Enter
Sleep 5s

Type "clear && cat 2-events.txt"
Sleep 400ms
Enter
Sleep 5s

Type "clear && cat 3-patch.txt"
Sleep 400ms
Enter
Sleep 6s

Type "clear && cat 4-cost.txt"
Sleep 400ms
Enter
Sleep 5s
