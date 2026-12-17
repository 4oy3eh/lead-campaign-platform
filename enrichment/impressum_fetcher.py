#!/usr/bin/env python3
"""
Website Fetcher - Web Scraper for Impressum Pages
Adapted from gemini_service.py
"""

import logging
import requests
from bs4 import BeautifulSoup
from typing import Optional

logger = logging.getLogger(__name__)


class WebsiteFetcher:
    """
    Fetch and extract text from websites (especially impressum pages)
    """
    
    def __init__(self, timeout: int = 10):
        """
        Initialize fetcher
        
        Args:
            timeout: Request timeout in seconds
        """
        self.timeout = timeout
        self.user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
    
    def fetch_impressum(self, url: str) -> Optional[str]:
        """
        Fetch impressum page and extract text
        
        Args:
            url: Impressum URL
        
        Returns:
            Extracted text or None if failed
        """
        try:
            # Add schema if missing
            if not url.startswith(('http://', 'https://')):
                url = 'https://' + url
            
            # Fetch with timeout
            response = requests.get(
                url,
                timeout=self.timeout,
                headers={'User-Agent': self.user_agent},
                allow_redirects=True
            )
            response.raise_for_status()
            
            # Parse HTML
            soup = BeautifulSoup(response.content, 'html.parser')
            
            # Remove scripts, styles, nav, footer, header
            for element in soup(['script', 'style', 'nav', 'footer', 'header', 'aside']):
                element.decompose()
            
            # Extract text
            text = soup.get_text(separator=' ', strip=True)
            
            # Clean up whitespace
            text = ' '.join(text.split())
            
            # Limit to reasonable size (10K chars should be plenty for impressum)
            text = text[:10000]
            
            if len(text) < 50:
                logger.warning(f"⚠️ Impressum too short ({len(text)} chars): {url}")
                return None
            
            logger.debug(f"✅ Fetched {len(text)} chars from {url}")
            
            return text
        
        except requests.Timeout:
            logger.warning(f"⏱️ Timeout fetching {url}")
            return None
        
        except requests.HTTPError as e:
            logger.warning(f"❌ HTTP error {e.response.status_code} for {url}")
            return None
        
        except Exception as e:
            logger.warning(f"❌ Failed to fetch {url}: {e}")
            return None


# ============================================================================
# Test
# ============================================================================

if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    
    fetcher = WebsiteFetcher()
    
    # Test with a real impressum URL
    test_url = "https://www.example.com/impressum"
    text = fetcher.fetch_impressum(test_url)
    
    if text:
        print(f"✅ Fetched {len(text)} characters")
        print(f"Preview: {text[:200]}...")
    else:
        print("❌ Failed to fetch")
