import requests
import json
import logging
import time

logger = logging.getLogger(__name__)

class SerpstatClient:
    def __init__(self, token: str, region: str = "g_ua"):
        self.token = token
        self.region = region
        self.base_url = f"https://api.serpstat.com/v4/?token={self.token}"

    def get_url_keywords(self, url: str) -> dict:
        """
        Fetches top 5 keywords for a specific URL from Serpstat.
        Used by Gemini as a tool.
        """
        if not self.token:
            return {"error": "API key not set"}

        payload = {
            "id": "1",
            "jsonrpc": "2.0",
            "method": "SerpstatUrlProcedure.getUrlKeywords",
            "params": {
                "url": url,
                "se": self.region,
                "size": 5,
                "sort": {"traff": "desc"}
            }
        }
        return self._make_request(payload)



    def get_url_competitors(self, url: str) -> dict:
        """
        Fetches competitors for a specific URL from Serpstat.
        """
        if not self.token:
            return {"error": "API key not set"}

        payload = {
            "id": "1",
            "jsonrpc": "2.0",
            "method": "SerpstatUrlProcedure.getUrlCompetitors",
            "params": {
                "url": url,
                "se": self.region,
                "size": 5,
                "sort": {"similarity": "desc"}
            }
        }
        return self._make_request(payload)

    def get_domain_info(self, domain: str) -> dict:
        """
        Fetches general domain information (visibility, traffic, keywords count) from Serpstat.
        """
        if not self.token:
            return {"error": "API key not set"}

        payload = {
            "id": "1",
            "jsonrpc": "2.0",
            "method": "SerpstatDomainProcedure.getDomainInfo",
            "params": {
                "domain": domain,
                "se": self.region
            }
        }
        return self._make_request(payload)

    def get_keyword_info(self, keyword: str) -> dict:
        """
        Fetches search volume, competition, and CPC for a specific keyword.
        """
        if not self.token:
            return {"error": "API key not set"}

        payload = {
            "id": "1",
            "jsonrpc": "2.0",
            "method": "SerpstatKeywordProcedure.getKeywordsInfo",
            "params": {
                "keywords": [keyword],
                "se": self.region
            }
        }
        return self._make_request(payload)

    def get_domain_missing_keywords(self, domain1: str, domain2: str) -> dict:
        """
        Finds keywords that domain2 ranks for, but domain1 does not.
        """
        if not self.token:
            return {"error": "API key not set"}

        payload = {
            "id": "1",
            "jsonrpc": "2.0",
            "method": "SerpstatDomainProcedure.getDomainIntersection",
            "params": {
                "domains": [domain2],
                "minus_domains": [domain1],
                "se": self.region,
                "size": 10,
                "sort": {"traff": "desc"}
            }
        }
        return self._make_request(payload)
        
    def get_backlinks_summary(self, domain: str) -> dict:
        """
        Fetches backlinks overview for a domain (trust rank, referring domains, etc).
        """
        if not self.token:
            return {"error": "API key not set"}

        payload = {
            "id": "1",
            "jsonrpc": "2.0",
            "method": "SerpstatBacklinksProcedure.getSummary",
            "params": {
                "domain": domain
            }
        }
        return self._make_request(payload)

    def _make_request(self, payload: dict) -> dict:
        try:
            response = requests.post(self.base_url, json=payload, timeout=45)
            if response.status_code == 200:
                data = response.json()
                if 'error' in data:
                    logger.error(f"Serpstat API Error: {data['error']}")
                    return {"error": data['error'].get('message', 'Unknown API Error')}
                if 'result' in data:
                    return data['result']
            return {"error": f"HTTP {response.status_code}: {response.text}"}
        except Exception as e:
            logger.error(f"Serpstat request failed: {e}")
            return {"error": str(e)}
