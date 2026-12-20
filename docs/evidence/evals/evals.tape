# The evals' comparison with their committed baselines (block 4): the PII detector over
# the invented corpus, then the RAG agent on the mock model. Rendered by
# `uv run --locked amp evidence render evals`, which first runs both evals and writes
# their output next to this tape (pii-eval.txt, rag-eval.txt), then this tape in VHS's
# pinned image; it shows that output, the evals ran before.

Output docs/evidence/evals/evals.gif

Set Shell "bash"
Set FontSize 15
Set Width 1280
Set Height 720
Set Padding 20
Set TypingSpeed 35ms
Set Theme "Dracula"

Hide
Type "cd docs/evidence/evals && export PS1='$ ' && clear"
Enter
Show

Type "cat pii-eval.txt"
Sleep 400ms
Enter
Sleep 7s

Type "clear && head -n 3 rag-eval.txt && tail -n 9 rag-eval.txt"
Sleep 400ms
Enter
Sleep 7s
