#!/usr/bin/env python3
"""
Base Controller - Common functionality for all controllers
Pattern: All controllers inherit from this base class
"""

from PyQt6.QtCore import QObject, pyqtSignal
import logging

logger = logging.getLogger(__name__)


class BaseController(QObject):
    """
    Base controller with common functionality
    
    Provides:
    - Error handling
    - Logging
    - Common signals
    
    All controllers should inherit from this
    """
    
    # Common signals
    error_occurred = pyqtSignal(str)  # error message
    status_changed = pyqtSignal(str)  # status message
    
    def __init__(self, db_manager, config):
        super().__init__()
        self.db = db_manager
        self.config = config
    
    def handle_error(self, error: Exception, context: str = "") -> bool:
        """
        Centralized error handling
        
        Args:
            error: Exception that occurred
            context: Context description (e.g. "Failed to load campaign")
        
        Returns:
            False (for easy return in error cases)
        """
        error_msg = f"{context}: {str(error)}" if context else str(error)
        logger.error(error_msg, exc_info=True)
        self.error_occurred.emit(error_msg)
        return False
    
    def log_info(self, message: str):
        """
        Centralized info logging
        
        Args:
            message: Info message to log
        """
        logger.info(message)
        self.status_changed.emit(message)
    
    def log_warning(self, message: str):
        """
        Centralized warning logging
        
        Args:
            message: Warning message to log
        """
        logger.warning(message)
    
    def log_debug(self, message: str):
        """
        Centralized debug logging
        
        Args:
            message: Debug message to log
        """
        logger.debug(message)