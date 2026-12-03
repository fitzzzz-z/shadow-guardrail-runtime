"""CLI entrypoint: python -m dashboard --db path/to/trade.sqlite --port 8876"""
from .server import main

if __name__ == "__main__":
    main()
