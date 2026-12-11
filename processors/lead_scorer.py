"""
Lead Scorer - Scores and prioritizes leads based on configured criteria
"""

from datetime import datetime, timedelta
import logging

logger = logging.getLogger(__name__)


class LeadScorer:
    def __init__(self, config):
        self.config = config
        self.priority_method = config.get("priority", "recency")
        self.days_to_consider = config.get("days_to_consider", 7)
        self.priority_districts = config.get("priority_districts", [])

    def calculate_priority(self, lead):
        """Calculate priority score for a lead (higher = more important)"""
        score = 50  # Base score

        if self.priority_method == "recency":
            score = self._score_by_recency(lead)
        elif self.priority_method == "size":
            score = self._score_by_size(lead)
        elif self.priority_method == "district":
            score = self._score_by_district(lead)

        return score

    def _score_by_recency(self, lead):
        """Score based on how recent the registration/application is"""
        score = 50

        # Check registration/application date
        date_field = (
            lead.get("registration_date")
            or lead.get("submission_date")
            or lead.get("scrape_date")
        )

        if date_field:
            try:
                if isinstance(date_field, str):
                    if "/" in date_field:
                        lead_date = datetime.strptime(date_field, "%d-%m-%Y")
                    else:
                        lead_date = datetime.strptime(date_field, "%Y-%m-%d")

                days_old = (datetime.now() - lead_date).days

                if days_old == 0:
                    score = 100  # Today
                elif days_old == 1:
                    score = 95  # Yesterday
                elif days_old <= 3:
                    score = 85
                elif days_old <= 7:
                    score = 75
                elif days_old <= 14:
                    score = 60
                elif days_old <= 30:
                    score = 40
                else:
                    score = 20

            except Exception as e:
                logger.debug(f"Date parsing failed for {lead.get('id')}: {e}")
                score = 50

        # Boost for priority districts
        if self.priority_districts and lead.get("district") in self.priority_districts:
            score += 20

        return min(score, 100)

    def _score_by_size(self, lead):
        """Score based on project/industry size"""
        score = 50

        size = lead.get("size", "").lower()
        category = lead.get("category", "").lower()

        if "large" in size or "large" in category:
            score = 90
        elif "medium" in size or "medium" in category:
            score = 70
        elif "small" in size or "small" in category:
            score = 50

        # Check for keywords indicating large projects
        project_name = lead.get("project_name", "").lower()
        if any(
            kw in project_name
            for kw in ["corporate", "tech park", "mall", "highrise", "industrial"]
        ):
            score += 20

        return min(score, 100)

    def _score_by_district(self, lead):
        """Score based on district priority"""
        score = 50

        if self.priority_districts:
            if lead.get("district") in self.priority_districts:
                score = 100
            else:
                score = 30
        else:
            # Default: boost major cities
            major_cities = [
                "Kolkata",
                "Howrah",
                "Hooghly",
                "North 24-Parganas",
                "South 24-Parganas",
            ]
            if lead.get("district") in major_cities:
                score = 80

        return min(score, 100)

    def sort_leads(self, leads):
        """Sort leads by priority score (descending)"""
        return sorted(leads, key=lambda x: x.get("scored_priority", 0), reverse=True)

    def filter_new_leads(self, leads, days=None):
        """Filter to only new leads within time window"""
        days = days or self.days_to_consider
        cutoff = datetime.now() - timedelta(days=days)

        new_leads = []
        for lead in leads:
            date_field = lead.get("registration_date") or lead.get("submission_date")

            if date_field:
                try:
                    if isinstance(date_field, str):
                        if "/" in date_field:
                            lead_date = datetime.strptime(date_field, "%d-%m-%Y")
                        else:
                            lead_date = datetime.strptime(date_field, "%Y-%m-%d")

                    if lead_date >= cutoff:
                        new_leads.append(lead)
                except:
                    pass

        return new_leads
