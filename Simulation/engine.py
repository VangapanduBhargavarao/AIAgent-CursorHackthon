import datetime
import uuid
import random

class SAPSimulation:
    def __init__(self):
        self.disk = {"data": 65.0, "logs": 10.0, "temp": 5.0} 
        self.jobs = [
            {"id": "JOB_01", "name": "ZFI_MONTH_END", "status": "SUCCESS", "safe_to_retry": True},
            {"id": "JOB_02", "name": "SAP_REORG_SPOOL", "status": "SUCCESS", "safe_to_retry": True},
            {"id": "JOB_03", "name": "ZMM_INVENTORY_SYNC", "status": "SUCCESS", "safe_to_retry": False}
        ]
        self.certs = [
            {"name": "SAPSSLS.pse", "days_remaining": 180},
            {"name": "SNC.pse", "days_remaining": 200},
            {"name": "SAPSSLC.pse", "days_remaining": 365}
        ]
        self.users = [
            {"username": "JDOE", "status": "ACTIVE"},
            {"username": "ASMI", "status": "ACTIVE"},
            {"username": "BWAYNE", "status": "ACTIVE"}
        ]
        self.srs = []
        self.logs = []
        self.global_status = "RUNNING"

    def get_total_disk(self):
        return self.disk["data"] + self.disk["logs"] + self.disk["temp"]

    def tick(self):
        """Only updates global status based on current state. NO random failures."""
        total_disk = self.get_total_disk()
        failed_jobs = [j for j in self.jobs if j["status"] == "FAILED"]
        expiring_certs = [c for c in self.certs if c["days_remaining"] <= 7]
        
        if total_disk > 95 or any(c["days_remaining"] == 0 for c in self.certs):
            self.global_status = "CRITICAL"
        elif total_disk > 85 or failed_jobs or expiring_certs:
            self.global_status = "WARNING"
        else:
            self.global_status = "RUNNING"

    def add_log(self, component, severity, message):
        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "event_id": str(uuid.uuid4())[:8],
            "component": component,
            "severity": severity,
            "message": message
        }
        self.logs.insert(0, log_entry)
        if len(self.logs) > 50: self.logs.pop()

    # ==========================================
    # MANUAL INJECTION METHODS
    # ==========================================
    def inject_disk_full(self):
        self.disk["logs"] = 25.0
        self.disk["temp"] = 8.0
        self.add_log("HANA_DB", "CRITICAL", "Filesystem capacity exceeded 95%. Triggering alerts.")

    def inject_job_failure(self):
        target = next((j for j in self.jobs if j["status"] == "SUCCESS"), None)
        if target:
            target["status"] = "FAILED"
            self.add_log("JOB_SCHEDULER", "ERROR", f"Job {target['name']} terminated with core dump.")

    def inject_cert_expiry(self):
        target = next((c for c in self.certs if c["days_remaining"] > 10), self.certs[0])
        target["days_remaining"] = 3
        self.add_log("SECURITY", "WARNING", f"Certificate {target['name']} is expiring in 3 days.")

    def inject_user_lock(self):
        target = next((u for u in self.users if u["status"] == "ACTIVE"), None)
        if target:
            target["status"] = "LOCKED"
            self.add_log("AUTH", "WARNING", f"User {target['username']} locked due to excessive failed logins.")

    def inject_sr(self):
        target_job = random.choice(self.jobs)
        action = random.choice(["HOLD", "RELEASE", "CHANGE_VARIANT"])
        sr_id = f"SR-{random.randint(1000, 9999)}"
        self.srs.append({"id": sr_id, "target_job": target_job["id"], "action": action, "status": "PENDING"})
        self.add_log("ITSM", "INFO", f"New Service Request {sr_id} received to {action} job {target_job['name']}.")

    def get_state(self):
        return {
            "status": self.global_status,
            "disk": {**self.disk, "total": self.get_total_disk()},
            "jobs": self.jobs,
            "certs": self.certs,
            "users": self.users,
            "srs": self.srs
        }