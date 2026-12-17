#!/usr/bin/env python3
"""
UI Log Handler - Captures Python logging and sends to PyQt6 widget
Thread-safe using Qt signals
"""

import logging
from PyQt6.QtCore import QObject, pyqtSignal
from datetime import datetime


class UILogHandler(logging.Handler, QObject):
    """
    Custom logging handler that emits Qt signals
    Thread-safe for use with workers
    
    Usage:
        ui_handler = UILogHandler()
        logging.getLogger().addHandler(ui_handler)
        ui_handler.log_signal.connect(logs_tab.append_log)
    """
    
    # Signal: (timestamp, level, message)
    log_signal = pyqtSignal(str, str, str)
    
    def __init__(self):
        logging.Handler.__init__(self)
        QObject.__init__(self)
        
        # Set format
        formatter = logging.Formatter('%(message)s')
        self.setFormatter(formatter)
        
        # Color map for levels
        self.level_colors = {
            'DEBUG': '#9E9E9E',    # Gray
            'INFO': '#2196F3',     # Blue
            'WARNING': '#FF9800',  # Orange
            'ERROR': '#F44336',    # Red
            'CRITICAL': '#B71C1C'  # Dark Red
        }
    
    def emit(self, record):
        """
        Called by logging system when log is created
        Emits Qt signal with log data
        """
        try:
            # Format log message
            msg = self.format(record)
            
            # Get level name
            level = record.levelname
            
            # Get timestamp
            timestamp = datetime.fromtimestamp(record.created).strftime('%H:%M:%S')
            
            # Emit signal (thread-safe)
            self.log_signal.emit(timestamp, level, msg)
        
        except Exception:
            # Don't let handler errors crash app
            self.handleError(record)
    
    def get_level_color(self, level: str) -> str:
        """Get color for log level"""
        return self.level_colors.get(level, '#212121')