"""
Manual Lead Import - Add your own leads via CSV
CSV Format: Project Name, Company, Email, Phone, District, Project Cost
"""

import csv
import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def import_leads_from_csv(csv_path):
    """Import leads from CSV file"""
    leads = []
    
    try:
        with open(csv_path, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                lead = {
                    "id": row.get("Company", "").replace(" ", "")[:10] + str(datetime.now().timestamp()),
                    "project_name": row.get("Project Name", ""),
                    "company": row.get("Company", ""),
                    "promoter_email": row.get("Email", ""),
                    "promoter_mobile": row.get("Phone", ""),
                    "district": row.get("District", ""),
                    "project_cost": row.get("Project Cost", ""),
                    "category": row.get("Category", "Manufacturing"),
                    "status": "Active",
                    "source": "manual",
                    "scrape_date": datetime.now().strftime("%Y-%m-%d"),
                    "is_new": True,
                    "scored_priority": 0,
                }
                
                cost_str = lead.get("project_cost", "").upper()
                if "CR" in cost_str:
                    try:
                        lead["scored_priority"] = int(float(cost_str.replace("CR", "").replace(",", "")) * 10
                    except:
                        pass
                        
                leads.append(lead)
                
        logger.info(f"Imported {len(leads)} leads from {csv_path}")
        
    except Exception as e:
        logger.error(f"CSV import failed: {e}")
        
    return leads


if __name__ == "__main__":
    # Create sample CSV template
    sample_csv = "Project Name,Company,Email,Phone,District,Project Cost,Category\n"
    sample_csv += "Tower 1,ABC Builders,info@abcbuild.com,9876543210,Kolkata,50 Crore,Real Estate\n"
    sample_csv += "Factory Unit,XYZ Industries,contact@xyzm.com,9988776655,Howrah,25 Crore,Manufacturing\n"
    
    with open("data/manual_leads_template.csv", "w") as f:
        f.write(sample_csv)
        
    print("Created template: data/manual_leads_template.csv")