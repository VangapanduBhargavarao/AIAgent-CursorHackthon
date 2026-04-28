from flask import Flask, render_template, jsonify, request
import datetime
import uuid
import csv
import os
import threading
import random

app = Flask(__name__)

LOG_FILE = "logs.csv"
LOG_HEADERS = ["timestamp", "log_id", "category", "severity", "entity_id", "agent_status", "message"]

if not os.path.exists(LOG_FILE):
    with open(LOG_FILE, mode='w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(LOG_HEADERS)

def write_log(category, severity, entity_id, message, agent_status="N/A"):
    log_entry = {
        "timestamp": datetime.datetime.now().isoformat(),
        "log_id": str(uuid.uuid4())[:8],
        "category": category,
        "severity": severity,
        "entity_id": entity_id,
        "agent_status": agent_status,
        "message": message
    }
    with open(LOG_FILE, mode='a', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow([log_entry[k] for k in LOG_HEADERS])
    
    state["recent_logs"].insert(0, log_entry)
    if len(state["recent_logs"]) > 100: # Increased buffer for the dedicated logs page
        state["recent_logs"].pop()
    
    return log_entry

# --- RANDOMIZED SAP ERROR MESSAGES ---
JOB_BREAK_REASONS = [
    "Core dump in ABAP program execution.",
    "Memory allocation failed in heap.",
    "Database deadlock detected on table MSEG.",
    "Timeout reading from remote RFC destination.",
    "Spool overflow: No space in spool directory."
]
JOB_RESCHEDULE_REASONS = [
    "Variant configuration mismatch causing immediate abort.",
    "Predecessor job failed to release target event.",
    "Background work process (BTC) starvation.",
    "User lacks authorization to schedule under target client.",
    "Time window violation - scheduling blocked."
]

# --- MOCK SAP STATE ---
state = {
    "jobs": [
        {"id": "BATCH_PAYROLL_RUN", "status": "FAILED", "retries": "0/3", "schedule": "0 2 * * *", "last_run": "1h ago"},
        {"id": "FI_GL_RECONCILE", "status": "RUNNING", "retries": "0/3", "schedule": "0 3 * * *", "last_run": "1h ago"},
        {"id": "HR_LEAVE_ACCRUAL", "status": "SCHEDULED", "retries": "0/3", "schedule": "0 3 * * 1", "last_run": "1h ago"},
        {"id": "MM_INVOICE_POSTING", "status": "SUCCESS", "retries": "2/3", "schedule": "0 */4 * * *", "last_run": "1h ago"},
        {"id": "SD_DELIVERY_SYNC", "status": "SUCCESS", "retries": "3/3", "schedule": "*/30 * * * *", "last_run": "1h ago"}
    ],
    "certs": [
        {"id": "sap-legacy.company.com", "issuer": "GoDaddy", "status": "WARNING", "expires_in": 2.0},
        {"id": "sap-prod.company.com", "issuer": "DigiCert", "status": "SUCCESS", "expires_in": 179.9},
        {"id": "sap-portal.company.com", "issuer": "LetsEncrypt", "status": "SUCCESS", "expires_in": 364.9}
    ],
    "users": [
        {"id": "asmith", "status": "ERROR", "reason": "ADMIN_LOCK", "failed_attempts": 0},
        {"id": "jdoe", "status": "ERROR", "reason": "ADMIN_LOCK", "failed_attempts": 0},
        {"id": "mchen", "status": "ERROR", "reason": "ADMIN_LOCK", "failed_attempts": 0},
        {"id": "rkhan", "status": "SUCCESS", "reason": "-", "failed_attempts": 0}
    ],
    "disks": [
        {"id": "/tmp", "status": "SUCCESS", "usage": 53.4, "capacity": "100 GB"},
        {"id": "/usr/sap", "status": "SUCCESS", "usage": 74.4, "capacity": "500 GB"},
        {"id": "/var/log", "status": "SUCCESS", "usage": 59.9, "capacity": "200 GB"}
    ],
    "recent_logs": []
}

# --- UI ROUTES ---
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/logs')
def view_logs():
    return render_template('logs_view.html')

@app.route('/api/state', methods=['GET'])
def get_state():
    return jsonify(state)


@app.route('/api/trigger', methods=['POST'])
def trigger_action():
    data = request.json
    entity_type = data.get("entity_type")
    entity_id = data.get("entity_id")
    action = data.get("action")
    if entity_type == "job":
        target = next((j for j in state["jobs"] if j["id"] == entity_id), None)
        if target:
            target["status"] = "FAILED" # Both break and reschedule cause failure
            if action == "break":
                reason = random.choice(JOB_BREAK_REASONS)
                write_log("JOB", "ERROR", entity_id, f"Execution Terminated: {reason}")
            elif action == "reschedule":
                reason = random.choice(JOB_RESCHEDULE_REASONS)
                write_log("JOB", "WARNING", entity_id, f"Reschedule Failed: {reason}")

    elif entity_type == "cert":
        target = next((c for c in state["certs"] if c["id"] == entity_id), None)
        if target and action == "expire":
            target["expires_in"] = 2.0
            target["status"] = "WARNING"
            write_log("CERT", "WARNING", entity_id, f"Certificate MANUAL_EXPIRE - {entity_id} set to expire soon.")

    elif entity_type == "user":
        target = next((u for u in state["users"] if u["id"] == entity_id), None)
        if target:
            if action == "lock_failed":
                target["failed_attempts"] += 3
                target["status"] = "ERROR"
                target["reason"] = "FAILED_ATTEMPTS"
                write_log("USER", "WARNING", entity_id, f"User {entity_id} locked due to failed authentication attempts.")
            elif action == "lock_admin":
                target["status"] = "ERROR"
                target["reason"] = "ADMIN_LOCK"
                write_log("USER", "WARNING", entity_id, f"User {entity_id} locked manually by administrator.")

    elif entity_type == "disk":
        target = next((d for d in state["disks"] if d["id"] == entity_id), None)
        if target and action == "add_usage":
            target["usage"] = min(100.0, target["usage"] + 5.0)
            target["status"] = "ERROR" if target["usage"] >= 75 else "SUCCESS"
            sev = "ERROR" if target["status"] == "ERROR" else "INFO"
            write_log("DISK", sev, entity_id, f"Disk usage increased to {target['usage']:.1f}% on mount {entity_id}")

    return jsonify({"success": True})


# ==========================================
# EXTERNAL AI AGENT API ENDPOINTS
# ==========================================
@app.route('/api/agent/logs', methods=['GET'])
def get_logs_for_agent():
    logs = []
    with open(LOG_FILE, mode='r', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader: logs.append(row)
    return jsonify(logs)

@app.route('/api/agent/status', methods=['POST'])
def agent_status_update():
    data = request.json
    entity_id = data.get("entity_id", "SYSTEM")
    agent_status = data.get("status", "working").upper() 
    message = data.get("message", "Agent action registered.")
    write_log("AGENT", "INFO", entity_id, message, agent_status=agent_status)
    return jsonify({"success": True, "message": "Status logged"})

@app.route('/api/agent/fix', methods=['POST'])
def agent_fix():
    data = request.json
    entity_type = data.get("entity_type")
    entity_id = data.get("entity_id")
    if entity_type == "job":
        target = next((j for j in state["jobs"] if j["id"] == entity_id), None)
        if target: 
            target["status"] = "SUCCESS"
            write_log("JOB", "SUCCESS", entity_id, f"Agent successfully repaired and restarted job {entity_id}", "FIXED")
            
    elif entity_type == "user":
        target = next((u for u in state["users"] if u["id"] == entity_id), None)
        if target:
            target["status"] = "SUCCESS"
            target["reason"] = "-"
            target["failed_attempts"] = 0
            write_log("USER", "SUCCESS", entity_id, f"Agent unlocked user {entity_id}", "FIXED")
            
    elif entity_type == "disk":
        target = next((d for d in state["disks"] if d["id"] == entity_id), None)
        if target:
            target["usage"] = 50.0
            target["status"] = "SUCCESS"
            write_log("DISK", "SUCCESS", entity_id, f"Agent purged logs. Disk {entity_id} reduced to 50%", "FIXED")

    elif entity_type == "cert":
        target = next((c for c in state["certs"] if c["id"] == entity_id), None)
        if target:
            target["expires_in"] = 365.0
            target["status"] = "SUCCESS"
            write_log("CERT", "SUCCESS", entity_id, f"Agent auto-renewed certificate for {entity_id}.", "FIXED")

    return jsonify({"success": True})

if __name__ == '__main__':
    write_log("SYSTEM", "INFO", "CORE", "Simulation Environment Initialized.", "READY")
    app.run(port=5000, debug=True)