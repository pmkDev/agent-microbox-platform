"""pip's ``__main__`` in the box: pip as ever, and when it fails for a package that is not in the
box, an explanation (missing.sh)."""

import os
import subprocess
import sys

if __name__ == "__main__":
    if sys.path[0] in ("", os.getcwd()):
        sys.path.pop(0)
    from pip._internal.cli.main import main

    status = main()
    if status:
        subprocess.run(  # noqa: S603
            [os.environ["AMP_PACKAGES"] + "/amp/missing.sh", "pip", *sys.argv[1:]], check=False
        )
    sys.exit(status)
