const $ = (sel) => document.querySelector(sel);

async function getJSON(url) {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error(`${url} -> ${resp.status}`);
  return resp.json();
}

function fmt(ts) {
  if (ts == null) return "—";
  return new Date(ts * 1000).toLocaleString();
}

function badge(status) {
  if (status == null) return '<span class="muted">—</span>';
  return `<span class="badge badge-${status}">${status}</span>`;
}

async function refresh() {
  const [alertsData, notifData, depData, impactData] = await Promise.all([
    getJSON("/api/alerts"),
    getJSON("/api/notifications"),
    getJSON("/api/dependencies"),
    getJSON("/api/impacts"),
  ]);

  const s = alertsData.silence;
  $("#silence-state").innerHTML = s.active
    ? `<span class="silence-on">🔕 静默中，剩余 ${Math.ceil(s.remaining_seconds)} 秒</span>（截止 ${fmt(s.until_ts)}，原因：${s.reason || "未填写"}）`
    : '<span class="silence-off">🔔 通知正常</span>';

  $("#alerts-table tbody").innerHTML = alertsData.alerts.map((a) => `
    <tr>
      <td><code>${a.fingerprint}</code></td>
      <td>${a.current_seq}</td>
      <td>${badge(a.status)}</td>
      <td>${a.round}</td>
      <td>${escapeHtml(a.summary)}</td>
      <td>${badge(a.firing_notify_status)}</td>
      <td>${badge(a.recovery_notify_status)}</td>
      <td>${fmt(a.updated_at)}</td>
    </tr>`).join("") || '<tr><td colspan="8" class="muted">暂无告警</td></tr>';

  $("#notifications-table tbody").innerHTML = notifData.notifications.map((n) => `
    <tr>
      <td><code>${n.notification_no}</code></td>
      <td>${n.fingerprint}</td>
      <td>${n.round}</td>
      <td>${n.kind}</td>
      <td>${badge(n.status)}</td>
      <td>${n.attempts}</td>
      <td>${n.last_error ? escapeHtml(n.last_error) : "—"}</td>
      <td>${fmt(n.enqueued_at)}</td>
      <td>${fmt(n.delivered_at)}</td>
    </tr>`).join("") || '<tr><td colspan="9" class="muted">暂无通知</td></tr>';

  $("#dependencies-table tbody").innerHTML = depData.dependencies.map((d) => `
    <tr>
      <td><code>${escapeHtml(d.upstream)}</code></td>
      <td>→</td>
      <td><code>${escapeHtml(d.downstream)}</code></td>
      <td>${fmt(d.created_at)}</td>
      <td><button type="button" class="secondary dep-del"
        data-upstream="${escapeAttr(d.upstream)}"
        data-downstream="${escapeAttr(d.downstream)}">删除</button></td>
    </tr>`).join("")
    || '<tr><td colspan="5" class="muted">暂无依赖，先在上方新增一条</td></tr>';

  $("#impacts-table tbody").innerHTML = impactData.impacts.map((i) => `
    <tr class="${i.active ? "impact-active" : "impact-ended"}">
      <td><code>${escapeHtml(i.target)}</code></td>
      <td><code>${escapeHtml(i.source)}</code></td>
      <td>${i.round}</td>
      <td>${i.active
        ? '<span class="badge badge-firing">影响中</span>'
        : '<span class="badge badge-recovered">已结束</span>'}</td>
      <td>${fmt(i.first_affected_at)}</td>
      <td>${fmt(i.ended_at)}</td>
      <td>${i.end_reason ? endReason(i.end_reason) : "—"}</td>
    </tr>`).join("")
    || '<tr><td colspan="7" class="muted">暂无影响记录</td></tr>';
}

function endReason(reason) {
  return reason === "recovered" ? "上游故障恢复"
    : reason === "dependency_removed" ? "依赖路径移除"
    : escapeHtml(reason);
}

function escapeAttr(s) {
  return escapeHtml(s);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

$("#silence-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const resp = await fetch("/api/silence", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      duration_seconds: Number($("#duration").value),
      reason: $("#reason").value,
    }),
  });
  if (!resp.ok) alert("设置失败: " + (await resp.text()));
  refresh();
});

$("#clear-silence").addEventListener("click", async () => {
  await fetch("/api/silence", { method: "DELETE" });
  refresh();
});

$("#dependency-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = {
    upstream: $("#dep-upstream").value.trim(),
    downstream: $("#dep-downstream").value.trim(),
  };
  const resp = await fetch("/api/dependencies", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const detail = await resp.json().catch(() => ({}));
    alert("新增依赖失败: " + (detail.detail?.message || detail.detail || resp.status));
  }
  $("#dep-upstream").value = "";
  $("#dep-downstream").value = "";
  refresh();
});

// Delete buttons are re-rendered every refresh, so delegate once on the table.
$("#dependencies-table").addEventListener("click", async (e) => {
  const btn = e.target.closest(".dep-del");
  if (!btn) return;
  const resp = await fetch("/api/dependencies", {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      upstream: btn.dataset.upstream,
      downstream: btn.dataset.downstream,
    }),
  });
  if (!resp.ok) alert("删除依赖失败: " + resp.status);
  refresh();
});

refresh();
setInterval(refresh, 2000);
