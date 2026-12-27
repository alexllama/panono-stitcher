#!/usr/bin/env python3
"""Launch the Panono Stitcher desktop app."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from panono_stitcher.app import main

if __name__ == '__main__':
    main()
