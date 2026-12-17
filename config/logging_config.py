#!/usr/bin/env python3
"""
Logging Configuration - Silence noisy third-party libraries
Add this to main.py BEFORE creating UILogHandler
"""

import logging

# ===== CONFIGURE LOGGING LEVELS =====

# Set root logger to INFO (not DEBUG)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

# Silence noisy third-party libraries
logging.getLogger('urllib3').setLevel(logging.WARNING)
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
logging.getLogger('PIL').setLevel(logging.WARNING)  # Image library
logging.getLogger('google').setLevel(logging.INFO)  # Google API
logging.getLogger('requests').setLevel(logging.WARNING)

# Keep our own loggers at DEBUG (for development)
logging.getLogger('__main__').setLevel(logging.INFO)
logging.getLogger('ui').setLevel(logging.INFO)
logging.getLogger('workers').setLevel(logging.INFO)
logging.getLogger('controllers').setLevel(logging.INFO)
logging.getLogger('shared').setLevel(logging.INFO)

# - INFO/WARNING/ERROR from our code
# - No DEBUG spam from urllib3, httpx, PIL