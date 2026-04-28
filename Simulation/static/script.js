async function fetchState() {
    const res = await fetch('/api/state');
    const data = await res.json();
    
    // Check if we are on the main dashboard (elements exist) before updating tables
    if (document.getElementById('kpi-jobs')) {
        document.getElementById('kpi-jobs').innerText = data.jobs.filter(j => j.status === 'FAILED').length;
        document.getElementById('kpi-users').innerText = data.users.filter(u => u.status === 'ERROR').length;
        document.getElementById('kpi-disk').innerText = data.disks.filter(d => d.usage >= 75).length;
        document.getElementById('kpi-certs').innerText = data.certs.filter(c => c.expires_in < 7).length;

        document.getElementById('table-jobs').innerHTML = data.jobs.map(j => `
            <tr>
                <td><strong>${j.id}</strong></td>
                <td><span class="status-badge status-${j.status}">${j.status}</span></td>
                <td>${j.retries}</td><td>${j.schedule}</td><td>${j.last_run}</td>
                <td>
                    <button class="btn" onclick="trigger('job', '${j.id}', 'reschedule')">Reschedule</button>
                    <button class="btn" onclick="trigger('job', '${j.id}', 'break')">Break</button>
                </td>
            </tr>
        `).join('');

        document.getElementById('table-certs').innerHTML = data.certs.map(c => `
            <tr>
                <td><strong>${c.id}</strong></td>
                <td>${c.issuer}</td>
                <td><span class="status-badge status-${c.status}">${c.status}</span></td>
                <td>${c.expires_in.toFixed(1)} days</td>
                <td><button class="btn" onclick="trigger('cert', '${c.id}', 'expire')">Expire Soon</button></td>
            </tr>
        `).join('');

        document.getElementById('table-users').innerHTML = data.users.map(u => `
            <tr>
                <td><strong>${u.id}</strong></td>
                <td><span class="status-badge status-${u.status}">${u.status}</span></td>
                <td>${u.reason}</td><td>${u.failed_attempts}</td>
                <td>
                    <button class="btn" onclick="trigger('user', '${u.id}', 'lock_failed')">Lock (Failed)</button>
                    <button class="btn" onclick="trigger('user', '${u.id}', 'lock_admin')">Lock (Admin)</button>
                </td>
            </tr>
        `).join('');

        document.getElementById('table-disks').innerHTML = data.disks.map(d => {
            // Gradient Color Logic: Orange (hue 35) to Red (hue 0) between 75% and 100%
            let barColor = '#10b981'; // Default Green
            if (d.usage >= 75) {
                let percentIntoCritical = Math.min(100, d.usage) - 75; // 0 to 25
                let hue = 35 - (percentIntoCritical * (35 / 25)); // Scales 35 down to 0
                hue = Math.max(0, hue);
                barColor = `hsl(${hue}, 90%, 50%)`;
            }

            return `
            <tr>
                <td><strong>${d.id}</strong></td>
                <td><span class="status-badge status-${d.status}">${d.status}</span></td>
                <td>
                    <div style="display:flex; align-items:center; gap:10px;">
                        <div class="progress-container">
                            <div class="progress-bar" style="width: ${d.usage}%; background-color: ${barColor};"></div>
                        </div>
                        <span>${d.usage.toFixed(1)}%</span>
                    </div>
                </td>
                <td>${d.capacity}</td>
                <td><button class="btn" onclick="trigger('disk', '${d.id}', 'add_usage')">+5% Usage</button></td>
            </tr>
            `;
        }).join('');
    }

    // This runs on BOTH pages (Dashboard and /logs)
    if (document.getElementById('log-stream')) {
        document.getElementById('log-stream').innerHTML = data.recent_logs.map(log => `
            <div class="log-item">
                <span class="status-badge status-${log.severity === 'INFO' ? 'RUNNING' : log.severity}">${log.severity}</span>
                <div style="flex-grow:1">
                    <div>
                        ${log.agent_status !== 'N/A' ? `<span class="log-agent-status">[Agent: ${log.agent_status}]</span>` : ''}
                        <strong>${log.category}</strong> [${log.entity_id}] — ${log.message}
                    </div>
                </div>
                <div style="margin-left:auto" class="log-time">${log.timestamp.split('T')[1].substring(0,8)}</div>
            </div>
        `).join('');
    }
}

async function trigger(entity, id, action) {
    await fetch('/api/trigger', { 
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            entity_type: entity,
            entity_id: id,
            action: action
        })
    });
    fetchState();
}

setInterval(fetchState, 1500);
fetchState();