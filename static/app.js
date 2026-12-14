/* MusicHero Download Panel — front-end */
const $ = (id) => document.getElementById(id);

const state = {
    songs: [],
    currentJobId: null,
    pollTimer: null,
};

/* ---------- helpers ---------- */
async function api(url, options = {}) {
    const response = await fetch(url, {
        headers: { "Content-Type": "application/json" },
        ...options,
    });
    let data = {};
    try { data = await response.json(); } catch (e) { data = {}; }
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
}

function toast(message, type = "") {
    const wrap = $("toastWrap");
    const node = document.createElement("div");
    node.className = `toast ${type}`;
    node.textContent = message;
    wrap.appendChild(node);
    setTimeout(() => node.remove(), 4200);
}

function formatDuration(seconds) {
    if (!seconds) return "-";
    const s = Math.round(Number(seconds));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function setPill(id, text, className) {
    const el = $(id);
    el.className = `pill ${className}`;
    el.lastChild.textContent = ` ${text}`;
}

/* ---------- theme ---------- */
function initTheme() {
    const saved = localStorage.getItem("musichero-panel-theme");
    document.documentElement.dataset.theme = saved || "dark";
}
$("themeBtn").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    localStorage.setItem("musichero-panel-theme", next);
});

/* ---------- data loading ---------- */
async function loadOverview() {
    const data = await api("/api/overview");
    setPill("pillToken", data.token.set ? "توکن فعال" : "بدون توکن", data.token.set ? "ok" : "off");
    setPill("pillLibrary", `${data.library.downloaded} آهنگ`, "ok");
    setPill("pillSchedule", data.schedule.enabled ? "هفتگی: روشن" : "هفتگی: خاموش", data.schedule.enabled ? "ok" : "warn");

    $("tokenCurrent").textContent = `توکن فعلی: ${data.token.masked} — منبع: ${data.token.source}`;
    $("tokenSource").textContent = `منبع: ${data.token.source}`;

    const schedule = data.schedule || {};
    $("scheduleEnabled").checked = !!schedule.enabled;
    $("scheduleDay").value = String(schedule.weekday ?? 0);
    $("scheduleTime").value = schedule.time || "03:00";
    $("scheduleInfo").textContent = `آخرین اجرا: ${schedule.lastRun || "هنوز اجرا نشده"}`;

    if (!state.currentJobId && data.recentJobs && data.recentJobs.length) {
        renderJob(data.recentJobs[0]);
    }
}

async function loadSongs() {
    const data = await api("/api/songs");
    state.songs = data.songs || [];
    renderSongs();

    const summary = data.summary || {};
    $("statTotal").textContent = summary.total ?? 0;
    $("statDownloaded").textContent = summary.downloaded ?? 0;
    $("statPending").textContent = summary.pending ?? 0;
    $("statExpired").textContent = summary.expired ?? 0;
    $("statSize").textContent = `${data.library?.sizeMB ?? "-"} MB`;

    const account = data.account || {};
    $("songsHint").textContent = `حساب: ${account.email || "-"} · اعتبار: ${account.credits ?? "-"} · باقیمانده: ${account.remain ?? "-"}`;
}

function renderSongs() {
    const body = $("songsBody");
    body.replaceChildren();

    if (!state.songs.length) {
        const row = document.createElement("tr");
        const cell = document.createElement("td");
        cell.colSpan = 7;
        cell.className = "empty";
        cell.textContent = "هیچ آهنگی پیدا نشد.";
        row.appendChild(cell);
        body.appendChild(row);
        return;
    }

    state.songs.forEach((song) => {
        const row = document.createElement("tr");

        const checkCell = document.createElement("td");
        const check = document.createElement("input");
        check.type = "checkbox";
        check.className = "song-check";
        check.dataset.id = song.id;
        check.disabled = !song.downloaded && !song.available;
        checkCell.appendChild(check);

        const titleCell = document.createElement("td");
        titleCell.className = "title";
        titleCell.textContent = song.title || "بدون عنوان";

        const dateCell = document.createElement("td");
        dateCell.className = "small";
        dateCell.textContent = song.created || "-";

        const durationCell = document.createElement("td");
        durationCell.className = "small";
        durationCell.textContent = formatDuration(song.duration);

        const statusCell = document.createElement("td");
        const badge = document.createElement("span");
        if (song.downloaded) {
            badge.className = "badge done";
            badge.textContent = "دانلود شده";
        } else if (song.available) {
            badge.className = "badge pending";
            badge.textContent = "آهنگ جدید";
        } else {
            badge.className = "badge expired";
            badge.textContent = "منقضی";
        }
        statusCell.appendChild(badge);

        const sizeCell = document.createElement("td");
        sizeCell.className = "small";
        sizeCell.textContent = song.downloaded ? `${song.sizeMB} MB` : "-";

        const actionCell = document.createElement("td");
        const btn = document.createElement("button");
        btn.className = "btn row-btn";
        btn.textContent = song.downloaded ? "دانلود مجدد" : "دانلود";
        btn.disabled = !song.available;
        btn.addEventListener("click", () => startJob([song.id], !!$("forceCheck").checked));
        actionCell.appendChild(btn);

        row.append(checkCell, titleCell, dateCell, durationCell, statusCell, sizeCell, actionCell);
        body.appendChild(row);
    });
}

$("selectAll").addEventListener("change", (event) => {
    document.querySelectorAll(".song-check").forEach((check) => {
        if (!check.disabled) check.checked = event.target.checked;
    });
});

/* ---------- jobs ---------- */
async function startJob(ids, force = false) {
    try {
        const data = await api("/api/download", {
            method: "POST",
            body: JSON.stringify({ ids, force }),
        });
        state.currentJobId = data.jobId;
        $("logBox").replaceChildren();
        toast(" job شروع شد.", "ok");
        pollJob();
    } catch (error) {
        toast(error.message, "error");
    }
}

function renderJob(job) {
    const statusLabels = { queued: "در صف", running: "در حال اجرا", done: "تمام شد", error: "خطا" };
    $("jobTitle").textContent = `${job.title} · ${statusLabels[job.status] || job.status}`;
    const total = Number(job.total || 0);
    const finished = Number(job.done || 0) + Number(job.skipped || 0) +
        Number(job.expired || 0) + Number(job.failed || 0);
    const percent = total ? Math.round((finished / total) * 100) : 0;
    $("progressBar").style.width = `${percent}%`;
    $("progressMeta").textContent =
        `${percent}% · ${job.done || 0} دانلود | ${job.skipped || 0} ردشده | ${job.expired || 0} منقضی | ${job.failed || 0} ناموفق`;

    const box = $("logBox");
    box.replaceChildren();
    (job.logs || []).forEach((entry) => {
        const line = document.createElement("div");
        line.className = `log ${entry.level}`;
        const time = document.createElement("span");
        time.className = "t";
        time.textContent = entry.time;
        line.append(time, document.createTextNode(entry.message));
        box.appendChild(line);
    });
    box.scrollTop = box.scrollHeight;
}

async function pollJob() {
    if (!state.currentJobId) return;
    try {
        const data = await api(`/api/jobs/${state.currentJobId}`);
        renderJob(data.job);
        if (["queued", "running"].includes(data.job.status)) {
            state.pollTimer = setTimeout(pollJob, 1200);
        } else {
            state.currentJobId = null;
            clearTimeout(state.pollTimer);
            toast(data.job.status === "done" ? "دانلود تمام شد." : "دانلود با خطا مواجه شد.",
                data.job.status === "done" ? "ok" : "error");
            loadOverview();
            loadSongs();
            loadReports();
        }
    } catch (error) {
        state.currentJobId = null;
        toast(error.message, "error");
    }
}

/* ---------- token ---------- */
$("saveTokenBtn").addEventListener("click", async () => {
    const token = $("tokenInput").value.trim();
    if (!token) return toast("لطفاً توکن جدید رو وارد کن.", "error");
    try {
        await api("/api/token", { method: "POST", body: JSON.stringify({ token }) });
        $("tokenInput").value = "";
        toast("توکن ذخیره شد.", "ok");
        loadOverview();
    } catch (error) { toast(error.message, "error"); }
});

$("testTokenBtn").addEventListener("click", async () => {
    try {
        const data = await api("/api/token/test", { method: "POST", body: "{}" });
        toast(`اتصال برقرار شد: ${data.email}`, "ok");
    } catch (error) { toast(error.message, "error"); }
});

$("deleteTokenBtn").addEventListener("click", async () => {
    if (!confirm("توکن فایل حذف شود؟ (توکن پیش فرض کد دوباره فعال میشود)")) return;
    try {
        await api("/api/token", { method: "DELETE" });
        toast("توکن حذف شد.", "ok");
        loadOverview();
    } catch (error) { toast(error.message, "error"); }
});

/* ---------- schedule ---------- */
$("saveScheduleBtn").addEventListener("click", async () => {
    try {
        await api("/api/schedule", {
            method: "POST",
            body: JSON.stringify({
                enabled: $("scheduleEnabled").checked,
                weekday: Number($("scheduleDay").value),
                time: $("scheduleTime").value,
            }),
        });
        toast("تنظیمات هفتگی ذخیره شد.", "ok");
        loadOverview();
    } catch (error) { toast(error.message, "error"); }
});

/* ---------- reports ---------- */
async function loadReports() {
    const data = await api("/api/reports");
    const grid = $("reportGrid");
    grid.replaceChildren();
    const boxes = [
        ["فایل های دانلود شده", data.library.files],
        ["گروه های ساخته شده", data.library.groups],
        ["حجم کل", `${data.library.sizeMB} MB`],
        [" job های اجرا شده", data.jobs.total],
        [" job های موفق", data.jobs.success],
        [" job های ناموفق", data.jobs.failed],
        ["دانلود توسط job ها", data.jobs.downloaded],
        ["ردشده (تکراری)", data.jobs.skipped],
    ];
    boxes.forEach(([label, value]) => {
        const box = document.createElement("div");
        box.className = "report-box";
        const small = document.createElement("small");
        small.textContent = label;
        const b = document.createElement("b");
        b.textContent = value;
        box.append(small, b);
        grid.appendChild(box);
    });
}

/* ---------- actions ---------- */
$("downloadAllBtn").addEventListener("click", () => startJob([], !!$("forceCheck").checked));
$("downloadSelectedBtn").addEventListener("click", () => {
    const ids = [...document.querySelectorAll(".song-check:checked")].map((check) => check.dataset.id);
    if (!ids.length) return toast("هیچ آهنگی انتخاب نشده.", "error");
    startJob(ids, !!$("forceCheck").checked);
});
$("refreshBtn").addEventListener("click", async () => {
    try { await loadSongs(); toast("لیست بهروزرسانی شد.", "ok"); }
    catch (error) { toast(error.message, "error"); }
});
$("refreshReportsBtn").addEventListener("click", async () => {
    try { await loadReports(); toast("گزارشات بهروزرسانی شد.", "ok"); }
    catch (error) { toast(error.message, "error"); }
});

/* ---------- init ---------- */
initTheme();
loadOverview().catch((error) => toast(error.message, "error"));
loadSongs().catch((error) => toast(error.message, "error"));
loadReports().catch((error) => toast(error.message, "error"));
setInterval(() => {
    if (!state.currentJobId) loadSongs().catch(() => {});
}, 60000);
