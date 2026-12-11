"""
Deduplicator - SQLite-based deduplication to avoid processing same leads twice
"""

import sqlite3
import logging
from datetime import datetime

logger = logging.getLogger(__name__)


class Deduplicator:
    def __init__(self, db_path):
        self.db_path = db_path
        self.conn = self._init_db()

    def _init_db(self):
        """Initialize SQLite database"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS seen_leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                first_seen DATE NOT NULL,
                last_seen DATE NOT NULL,
                UNIQUE(source, lead_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS scrape_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                scrape_date DATE NOT NULL,
                total_leads INTEGER DEFAULT 0,
                new_leads INTEGER DEFAULT 0
            )
        """)

        conn.commit()
        return conn

    def is_new_lead(self, source, lead_id):
        """Check if lead is new (not seen before)"""
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM seen_leads WHERE source = ? AND lead_id = ?",
            (source, lead_id),
        )
        count = cursor.fetchone()[0]
        return count == 0

    def mark_as_seen(self, source, lead_id):
        """Mark a lead as seen"""
        cursor = self.conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")

        cursor.execute(
            """
            INSERT OR REPLACE INTO seen_leads (source, lead_id, first_seen, last_seen)
            VALUES (?, ?, COALESCE((SELECT first_seen FROM seen_leads WHERE source = ? AND lead_id = ?), ?), ?)
        """,
            (source, lead_id, source, lead_id, today, today),
        )

        self.conn.commit()

    def get_seen_count(self, source):
        """Get count of seen leads for a source"""
        cursor = self.conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM seen_leads WHERE source = ?", (source,))
        return cursor.fetchone()[0]

    def log_scrape(self, source, total, new):
        """Log scrape results"""
        cursor = self.conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")

        cursor.execute(
            """
            INSERT INTO scrape_history (source, scrape_date, total_leads, new_leads)
            VALUES (?, ?, ?, ?)
        """,
            (source, today, total, new),
        )

        self.conn.commit()

    def get_scrape_history(self, days=7):
        """Get scrape history for last N days"""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            SELECT source, scrape_date, total_leads, new_leads
            FROM scrape_history
            WHERE scrape_date >= date('now', '-' || ? || ' days')
            ORDER BY scrape_date DESC
        """,
            (days,),
        )

        return cursor.fetchall()

    def get_last_scrape_date(self):
        """Get the most recent scrape date that found any new leads."""
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT MAX(scrape_date) FROM scrape_history WHERE new_leads > 0"
        )
        result = cursor.fetchone()[0]
        return result

    def get_last_successful_scrape_date(self, source=None):
        """
        Most recent scrape date where we successfully *ran*, regardless of
        whether any new leads were found. A zero-new-leads day still counts —
        it just means nothing new happened that day.

        Used to compute the incremental lookback window so consecutive runs
        don't keep refetching the same 14-day window every time.

        Returns 'YYYY-MM-DD' or None if the table is empty.
        """
        cursor = self.conn.cursor()
        if source:
            cursor.execute(
                "SELECT MAX(scrape_date) FROM scrape_history WHERE source = ?",
                (source,),
            )
        else:
            cursor.execute("SELECT MAX(scrape_date) FROM scrape_history")
        return cursor.fetchone()[0]

    def close(self):
        """Close database connection"""
        if self.conn:
            self.conn.close()
