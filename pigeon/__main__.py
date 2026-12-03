import sys


def main() -> int:
    # Cursor runs the hook before every Pigeon tool call, so skip loading the CLI.
    if sys.argv[1:] == ["cursor-hook"]:
        from .cursor import run_hook

        return run_hook()
    from .cli import main as cli_main

    return cli_main()


if __name__ == "__main__":
    sys.exit(main())
