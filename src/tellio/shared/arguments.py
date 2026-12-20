"""Shared command-line arguments."""

import argparse


def chapter_parser(description):
    p = argparse.ArgumentParser(description=description)
    p.add_argument("slug", help="story folder name, e.g. quan-khi")
    p.add_argument("--chapters", default="", help="e.g. 1-3,5 (default: all fetched)")
    return p
