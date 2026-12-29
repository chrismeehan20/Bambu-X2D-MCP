"""Launch this checkout from any working directory, even when macOS hides editable .pth files."""
from pathlib import Path
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    from bambu_mcp.server import main

    main()
