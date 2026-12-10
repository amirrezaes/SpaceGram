// Secondary screens. app.js imports this module and this module imports app.js back; that is safe because
// app.js exports are only touched inside component methods/setup, never while the module is evaluated.
import { api, on, fmtBytes, fmtDate, fmtDateTime, ago, copyText, Icon } from "/static/lib.js";
import { store, toast, fail, ask, confirmDialog, promptDialog, loadFolders, folderName, go, actions } from "/static/app.js";

// =================================================================== admin sign-in / first-run setup
export const AuthScreen = {
  components: { Icon }, props: { mode: String }, emits: ["done"],
  data: () => ({ password: "", confirm: "", error: "", busy: false }),
  methods: {
    async submit() {
      this.error = "";
      if (this.mode === "setup" && this.password !== this.confirm) { this.error = "Passwords do not match"; return; }
      if (this.mode === "setup" && this.password.length < 8) { this.error = "Use at least 8 characters"; return; }
      this.busy = true;
      try { await api(this.mode === "setup" ? "/api/session/setup" : "/api/session/login", { method: "POST", body: { password: this.password } }); this.$emit("done"); }
      catch (e) { this.error = e.message; } finally { this.busy = false; }
    },
  },
  template: `<div class="auth-wrap"><form class="auth-card" @submit.prevent="submit">
    <div class="brand"><div class="brand-mark"><Icon name="send"/></div>Telegram Drive</div>
    <template v-if="mode === 'setup'"><h1>Welcome</h1><p class="lead">Create the administrator password that protects this server's web interface.</p></template>
    <template v-else><h1>Sign in</h1><p class="lead">Enter the administrator password for this server.</p></template>
    <div class="col gap-16">
      <label class="field">Password<input class="input" type="password" v-model="password" autofocus :autocomplete="mode === 'setup' ? 'new-password' : 'current-password'"></label>
      <label v-if="mode === 'setup'" class="field">Confirm password<input class="input" type="password" v-model="confirm" autocomplete="new-password"></label>
      <div v-if="error" class="error-text" style="margin:0">{{ error }}</div>
      <button class="btn primary block" :disabled="busy || !password">{{ mode === 'setup' ? 'Create password' : 'Sign in' }}</button>
    </div>
    <p v-if="mode === 'setup'" class="small muted" style="margin:18px 0 0">Tip: set <span class="mono">TGDRIVE_ADMIN_PASSWORD</span> to manage this from your container environment instead.</p>
  </form></div>`,
};

// =================================================================== Telegram account onboarding
export const TelegramSetup = {
  components: { Icon },
  data: () => ({ apiId: "", apiHash: "", phone: "", code: "", password: "", busy: false, error: "" }),
  computed: {
    t() { return store.telegram || {}; },
    step() { return { no_credentials: 1, connecting: 2, offline: 2, phone_required: 2, qr: 2, code_required: 3, password_required: 4 }[this.t.status] || 2; },
    qrSrc() { return "/api/telegram/qr.svg?v=" + encodeURIComponent(this.t.qr_url || ""); },
  },
  created() { store.onboarding = true; },
  methods: {
    async call(path, body) {
      this.busy = true; this.error = "";
      try { const s = await api(path, { method: "POST", body: body || {} }); if (s && s.status) store.telegram = { ...store.telegram, ...s }; }
      catch (e) { this.error = e.message; } finally { this.busy = false; }
    },
    creds() { this.call("/api/telegram/credentials", { api_id: Number(this.apiId), api_hash: this.apiHash.trim() }); },
    sendCode() { this.call("/api/telegram/code", { phone: this.phone }); },
    signIn() { this.call("/api/telegram/sign-in", { code: this.code }); this.code = ""; },
    pass() { this.call("/api/telegram/password", { password: this.password }); this.password = ""; },
    qr() { this.call("/api/telegram/qr"); },
    cancel() { this.call("/api/telegram/cancel"); },
    resend() { this.call("/api/telegram/resend"); },
    async signOutAdmin() { await api("/api/session/logout", { method: "POST" }); location.reload(); },
  },
  template: `<div class="auth-wrap"><div class="auth-card">
    <div class="brand"><div class="brand-mark"><Icon name="send"/></div>Telegram Drive</div>
    <div class="steps"><span v-for="i in 4" :key="i" :class="{on: i <= step}"></span></div>

    <form v-if="t.status === 'no_credentials'" class="col gap-16" @submit.prevent="creds">
      <div><h1>Connect your Telegram app</h1><p class="lead" style="margin:0">Create an application at <b>my.telegram.org → API development tools</b> and paste its credentials. They are stored on this server only.</p></div>
      <label class="field">API ID<input class="input" v-model="apiId" inputmode="numeric" autofocus></label>
      <label class="field">API hash<input class="input mono" v-model="apiHash" autocomplete="off"></label>
      <button class="btn primary block" :disabled="busy || !apiId || !apiHash">Continue</button>
    </form>

    <div v-else-if="t.status === 'connecting' || t.status === 'offline'" class="col" style="align-items:center;text-align:center;padding:20px 0">
      <span class="spinner"></span><h1 style="margin-top:14px">{{ t.status === 'offline' ? 'Telegram unreachable' : 'Connecting to Telegram…' }}</h1>
      <p class="lead">{{ t.error || 'This usually takes a few seconds.' }}</p>
      <button v-if="t.status === 'offline'" class="btn" @click="go('/settings?tab=network'); store.onboarding = false">Configure a proxy</button>
    </div>

    <form v-else-if="t.status === 'phone_required'" class="col gap-16" @submit.prevent="sendCode">
      <div><h1>Sign in to Telegram</h1><p class="lead" style="margin:0">Use the account whose Saved Messages and channels will store your files.</p></div>
      <label class="field">Phone number<input class="input" v-model="phone" type="tel" placeholder="+1 555 123 4567" autofocus autocomplete="tel"></label>
      <button class="btn primary block" :disabled="busy || !phone">Send code</button>
      <div class="row muted small" style="justify-content:center">or</div>
      <button type="button" class="btn block" :disabled="busy" @click="qr"><Icon name="qr"/>Sign in with a QR code</button>
    </form>

    <div v-else-if="t.status === 'qr'" class="col" style="text-align:center">
      <h1>Scan with Telegram</h1><p class="lead">On your phone open <b>Settings → Devices → Link Desktop Device</b> and scan this code.</p>
      <div class="qr"><img v-if="t.qr_url" :src="qrSrc" alt="QR code"><span v-else class="spinner"></span></div>
      <button class="btn" @click="cancel">Use phone number instead</button>
    </div>

    <form v-else-if="t.status === 'code_required'" class="col gap-16" @submit.prevent="signIn">
      <div><h1>Enter the code</h1><p class="lead" style="margin:0">Sent to {{ t.phone }} {{ t.code_type === 'app' ? 'in the Telegram app' : t.code_type === 'sms' ? 'by SMS' : '' }}.</p></div>
      <label class="field">Login code<input class="input" v-model="code" inputmode="numeric" autocomplete="one-time-code" autofocus style="font-size:20px;letter-spacing:.3em;height:48px"></label>
      <button class="btn primary block" :disabled="busy || !code">Sign in</button>
      <div class="row" style="justify-content:space-between"><button type="button" class="btn ghost sm" @click="cancel">Change number</button>
        <button type="button" class="btn ghost sm" :disabled="busy || t.resend_in > 0" @click="resend">{{ t.resend_in > 0 ? 'Resend in ' + t.resend_in + 's' : 'Resend code' }}</button></div>
    </form>

    <form v-else-if="t.status === 'password_required'" class="col gap-16" @submit.prevent="pass">
      <div><h1>Two-step verification</h1><p class="lead" style="margin:0">Your account is protected with an additional password.</p></div>
      <label class="field">Password <span v-if="t.password_hint" class="hint">Hint: {{ t.password_hint }}</span><input class="input" type="password" v-model="password" autofocus autocomplete="current-password"></label>
      <button class="btn primary block" :disabled="busy || !password">Continue</button>
      <button type="button" class="btn ghost sm" @click="cancel">Start over</button>
    </form>

    <div v-if="error || (t.error && t.status !== 'offline')" class="error-text">{{ error || t.error }}</div>
    <div class="row mt-16" style="justify-content:space-between"><span class="small muted">Step {{ step }} of 4</span><button class="btn ghost sm" @click="signOutAdmin"><Icon name="logout" size="sm"/>Sign out</button></div>
  </div></div>`,
  setup() { return { store, go }; },
};

// =================================================================== shared links
export const SharesPage = {
  components: { Icon },
  data: () => ({ rows: null }),
  created() { this.load(); },
  methods: {
    async load() { try { this.rows = await api("/api/shares"); } catch (e) { fail(e); } },
    copy(r) { copyText(r.url); toast("Link copied", "success"); },
    async revoke(r) { if (!(await confirmDialog("Revoke link?", `“${r.file_name}” will no longer be reachable through this link.`, { danger: true, ok: "Revoke" }))) return;
      try { await api(`/api/shares/${r.id}`, { method: "DELETE" }); this.load(); } catch (e) { fail(e); } },
  },
  setup() { return { fmtBytes, fmtDateTime, ago }; },
  template: `<div class="page">
    <p class="muted" style="margin-top:0">Public links let anyone download a single file from this server without signing in. Encrypted files cannot be shared.</p>
    <div v-if="rows && !rows.length" class="empty"><div><div class="ill"><Icon name="link" size="xl"/></div><h3>No shared links</h3><p>Right-click a file and choose “Share link…”.</p></div></div>
    <div v-else-if="rows" class="card" style="padding:6px 10px"><table class="tbl"><thead><tr><th>File</th><th>Protection</th><th>Downloads</th><th>Expires</th><th></th></tr></thead><tbody>
      <tr v-for="r in rows" :key="r.id"><td><div style="font-weight:600" class="truncate">{{ r.file_name }}</div><div class="small muted">{{ fmtBytes(r.file_size) }} · created {{ ago(r.created_at) }}</div></td>
        <td><span v-if="r.has_password" class="badge blue"><Icon name="lock" size="sm"/>Password</span><span v-else class="badge">Open</span></td>
        <td>{{ r.downloads }}<span class="muted">{{ r.max_downloads ? ' / ' + r.max_downloads : '' }}</span></td>
        <td><span v-if="r.expired" class="badge red">Expired</span><span v-else-if="r.expires_at">{{ fmtDateTime(r.expires_at) }}</span><span v-else class="muted">Never</span></td>
        <td style="text-align:right;white-space:nowrap"><button class="icon-btn" title="Copy link" @click="copy(r)"><Icon name="copy"/></button><a class="icon-btn" :href="r.url" target="_blank" rel="noopener" title="Open"><Icon name="globe"/></a>
          <button class="icon-btn" title="Revoke" @click="revoke(r)"><Icon name="trash"/></button></td></tr></tbody></table></div>
  </div>`,
};

// =================================================================== trash
export const TrashPage = {
  components: { Icon },
  data: () => ({ rows: null }),
  created() { this.load(); this.off = on("files.changed", () => this.load()); },
  unmounted() { this.off?.(); },
  computed: { days() { return store.prefs.trash_days; } },
  methods: {
    async load() { try { this.rows = await api("/api/trash"); } catch (e) { fail(e); } },
    async restore(rows) { try { await api("/api/files/action", { method: "POST", body: { action: "restore", items: rows.map((r) => ({ folder_id: r.folder_id, message_id: r.message_id })) } }); toast("Restored", "success"); this.load(); } catch (e) { fail(e); } },
    async purge(r) { if (!(await confirmDialog("Delete permanently?", `“${r.name}” will be deleted from Telegram now.`, { danger: true, ok: "Delete" }))) return;
      try { await api("/api/files/action", { method: "POST", body: { action: "delete", permanent: true, items: [{ folder_id: r.folder_id, message_id: r.message_id }] } }); this.load(); } catch (e) { fail(e); } },
    async empty() { if (!(await confirmDialog("Empty trash?", `${this.rows.length} file(s) will be deleted from Telegram. This cannot be undone.`, { danger: true, ok: "Empty trash" }))) return;
      try { const r = await api("/api/trash/empty", { method: "POST" }); toast(`Deleted ${r.deleted} file(s)`, "success"); this.load(); loadFolders(); } catch (e) { fail(e); } },
  },
  setup() { return { fmtBytes, fmtDateTime, ago, go }; },
  template: `<div class="page">
    <div class="row" style="margin-bottom:14px"><p class="muted grow" style="margin:0">{{ days > 0 ? 'Deleted files stay on Telegram for ' + days + ' days before they are removed for good.' : 'Trash is turned off: deletions are immediate.' }}
      <a href="#/settings" class="small">Change</a></p>
      <button v-if="rows && rows.length" class="btn" @click="restore(rows)"><Icon name="rotate" size="sm"/>Restore all</button>
      <button v-if="rows && rows.length" class="btn danger" @click="empty"><Icon name="trash" size="sm"/>Empty trash</button></div>
    <div v-if="rows && !rows.length" class="empty"><div><div class="ill"><Icon name="trash" size="xl"/></div><h3>Trash is empty</h3></div></div>
    <div v-else-if="rows" class="card" style="padding:6px 10px"><table class="tbl"><thead><tr><th>Name</th><th>Folder</th><th>Size</th><th>Deleted</th><th>Removed</th><th></th></tr></thead><tbody>
      <tr v-for="r in rows" :key="r.folder_id + ':' + r.message_id"><td class="truncate" style="max-width:320px;font-weight:600">{{ r.name }}</td><td class="muted">{{ r.folder_name || 'Saved Messages' }}</td>
        <td>{{ fmtBytes(r.size) }}</td><td class="muted">{{ ago(r.requested_at) }}</td><td class="muted">{{ fmtDateTime(r.delete_after) }}</td>
        <td style="text-align:right;white-space:nowrap"><button class="btn sm" @click="restore([r])">Restore</button> <button class="icon-btn" title="Delete now" @click="purge(r)"><Icon name="trash"/></button></td></tr></tbody></table></div>
  </div>`,
};

// =================================================================== folder sync
const DIRECTION_LABEL = { upload_only: "Upload only (server → Telegram)", download_only: "Download only (Telegram → server)", bidirectional: "Two-way" };
const PHASE = { idle: ["", "Idle"], waiting: ["amber", "Waiting"], scanning: ["blue", "Scanning"], syncing: ["blue", "Syncing"], paused: ["amber", "Paused"], ready: ["green", "Up to date"] };

const PairEditor = {
  components: { Icon }, props: ["pair", "root"], emits: ["close", "saved"],
  data() {
    const p = this.pair || {};
    return { f: { local_path: p.local_path ? p.local_path.replace(this.root + "/", "") : "", channel_id: p.channel_id ?? "", label: p.label || "",
      direction: p.direction || "upload_only", encryption: p.encryption === "vault" ? "vault" : "standard", is_active: p.is_active ?? false,
      propagate: p.preferences?.propagate_deletions ?? false, adopt: p.preferences?.adopt_matching_files ?? false,
      ignores: (p.preferences?.ignore_patterns || [".git/", "node_modules/", ".DS_Store", "Thumbs.db", "desktop.ini", "@eaDir/", "#recycle/"]).join("\n") }, busy: false };
  },
  computed: { folders() { return store.folders.filter((x) => x.id !== 0); } },
  methods: {
    async save() {
      this.busy = true;
      const preferences = { propagate_deletions: this.f.propagate, adopt_matching_files: this.f.adopt, pause_on_conflicts: true,
        ignore_patterns: this.f.ignores.split("\n").map((s) => s.trim()).filter(Boolean) };
      try {
        if (this.pair) await api(`/api/sync/pairs/${this.pair.id}`, { method: "PATCH", body: { label: this.f.label, direction: this.f.direction, encryption: this.f.encryption, preferences } });
        else await api("/api/sync/pairs", { method: "POST", body: { local_path: this.f.local_path, channel_id: Number(this.f.channel_id), label: this.f.label || null,
          direction: this.f.direction, encryption: this.f.encryption, preferences, is_active: false } });
        toast(this.pair ? "Sync pair updated" : "Sync pair created — preview it, then activate", "success"); this.$emit("saved");
      } catch (e) { fail(e); } finally { this.busy = false; }
    },
  },
  template: `<div class="overlay" @mousedown.self="$emit('close')"><div class="modal wide"><div class="modal-head"><h2>{{ pair ? 'Edit sync pair' : 'New sync pair' }}</h2><button class="icon-btn" @click="$emit('close')"><Icon name="x"/></button></div>
    <div class="modal-body col gap-16">
      <div class="row gap-16" style="align-items:flex-start">
        <label class="field grow">Server folder <span class="hint">Relative to {{ root }}</span><input class="input mono" v-model="f.local_path" :disabled="!!pair" placeholder="photos"></label>
        <label class="field grow">Telegram folder<select class="input" v-model="f.channel_id" :disabled="!!pair"><option value="" disabled>Choose…</option><option v-for="x in folders" :key="x.id" :value="x.id">{{ x.name }}</option></select></label></div>
      <label class="field">Label <span class="hint">Optional</span><input class="input" v-model="f.label"></label>
      <div class="row gap-16"><label class="field grow">Direction<select class="input" v-model="f.direction"><option v-for="(l, k) in DIRECTION_LABEL" :key="k" :value="k">{{ l }}</option></select></label>
        <label class="field grow">Encryption<select class="input" v-model="f.encryption"><option value="standard">None</option><option value="vault">Encrypt uploads with the vault</option></select></label></div>
      <label class="check"><input type="checkbox" v-model="f.propagate"><span><b>Propagate deletions</b><br><span class="small muted">Deleting a file on one side deletes it on the other. Off by default; a safety guard aborts runs that would delete more than half the synced files.</span></span></label>
      <label class="check"><input type="checkbox" v-model="f.adopt"><span><b>Adopt matching files</b><br><span class="small muted">Treat identical files that already exist on both sides as synced instead of reporting conflicts.</span></span></label>
      <label class="field">Ignore patterns <span class="hint">One per line; trailing “/” matches folders, * and ? are wildcards</span><textarea class="input mono" rows="5" v-model="f.ignores"></textarea></label>
    </div>
    <div class="modal-foot"><button class="btn" @click="$emit('close')">Cancel</button><button class="btn primary" :disabled="busy || (!pair && (!f.local_path || f.channel_id === ''))" @click="save">{{ pair ? 'Save' : 'Create pair' }}</button></div></div></div>`,
  setup() { return { DIRECTION_LABEL }; },
};

const PreviewModal = {
  components: { Icon }, props: ["pair"], emits: ["close"],
  data: () => ({ p: null }),
  async created() { try { this.p = await api(`/api/sync/pairs/${this.pair.id}/preview`); } catch (e) { fail(e); this.$emit("close"); } },
  template: `<div class="overlay" @mousedown.self="$emit('close')"><div class="modal wide"><div class="modal-head"><h2>Preview: {{ pair.label }}</h2><button class="icon-btn" @click="$emit('close')"><Icon name="x"/></button></div>
    <div class="modal-body"><div v-if="!p" class="row"><span class="spinner"></span>Comparing server and Telegram…</div>
      <template v-else><div v-if="p.error" class="callout danger" style="margin-bottom:12px"><Icon name="alert"/>{{ p.error }}</div>
        <div v-for="w in p.warnings || []" :key="w" class="callout warn" style="margin-bottom:12px"><Icon name="alert"/>{{ w }}</div>
        <div class="row wrap" style="margin-bottom:12px"><span class="badge">{{ p.local_files ?? 0 }} on server</span><span class="badge">{{ p.remote_files ?? 0 }} on Telegram</span>
          <span v-for="(n, k) in p.counts" :key="k" class="badge blue">{{ n }} × {{ k.replace(/_/g, ' ') }}</span></div>
        <div v-if="!p.operations.length && !p.error" class="empty" style="padding:30px"><div><h3>Everything is in sync</h3></div></div>
        <div v-else style="max-height:46vh;overflow:auto"><table class="tbl"><tbody><tr v-for="(o, i) in p.operations" :key="i"><td style="width:150px"><span class="badge" :class="o.action.includes('delete') ? 'red' : o.action === 'conflict' ? 'amber' : 'blue'">{{ o.action.replace(/_/g, ' ') }}</span></td>
          <td class="mono" style="word-break:break-all">{{ o.path }}</td><td class="small muted">{{ o.detail }}</td></tr></tbody></table></div></template></div>
    <div class="modal-foot"><button class="btn" @click="$emit('close')">Close</button></div></div></div>`,
};

export const SyncPage = {
  components: { Icon, PairEditor, PreviewModal },
  data: () => ({ data: null, conflicts: [], log: [], editing: null, previewing: null }),
  created() { this.load(); this.offs = [on("sync.status", () => this.soon()), on("sync.operation", () => this.soon())]; },
  unmounted() { this.offs.forEach((f) => f()); clearTimeout(this.t); },
  methods: {
    soon() { clearTimeout(this.t); this.t = setTimeout(() => this.load(), 800); },
    async load() {
      try { [this.data, this.conflicts, this.log] = await Promise.all([api("/api/sync"), api("/api/sync/conflicts"), api("/api/sync/log?limit=80")]); } catch (e) { fail(e); }
    },
    async settings(patch) { try { await api("/api/sync/settings", { method: "PUT", body: patch }); this.load(); } catch (e) { fail(e); } },
    async toggle(p) { try { await api(`/api/sync/pairs/${p.id}`, { method: "PATCH", body: { is_active: !p.is_active } }); this.load(); } catch (e) { fail(e); } },
    async remove(p) { if (!(await confirmDialog("Remove sync pair?", "Files are not deleted on either side; only the mapping and its sync history are removed.", { danger: true, ok: "Remove" }))) return;
      try { await api(`/api/sync/pairs/${p.id}`, { method: "DELETE" }); this.load(); } catch (e) { fail(e); } },
    async resolve(c, resolution) { try { await api("/api/sync/conflicts/resolve", { method: "POST", body: { pair_id: c.pair_id, path: c.relative_path, resolution } }); this.load(); } catch (e) { fail(e); } },
    run() { api("/api/sync/run", { method: "POST" }).then(() => toast("Sync started")).catch(fail); },
    phase(p) { return PHASE[p.status?.phase || "idle"] || ["", p.status?.phase]; },
    saved() { this.editing = null; this.load(); },
  },
  setup() { return { fmtDateTime, ago, folderName, DIRECTION_LABEL }; },
  template: `<div class="page" v-if="data">
    <div class="card"><div class="row"><div class="grow"><h2>Folder Sync</h2><p class="desc" style="margin:0">Keep folders on the server's <span class="mono">{{ data.status.sync_root }}</span> volume in step with Telegram folders. Conflicts are never resolved automatically.</p></div>
      <label class="switch"><input type="checkbox" :checked="data.status.enabled" @change="settings({enabled: $event.target.checked})"><span></span></label></div>
      <div class="row gap-16 mt-16 wrap"><label class="field">Change detection<select class="input" :value="data.status.scanner" @change="settings({scanner: $event.target.value})"><option value="full">Full scan each run (safest)</option><option value="incremental">Incremental (file watcher + periodic rehash)</option></select></label>
        <label class="field">Debounce<select class="input" :value="data.status.debounce_ms" @change="settings({debounce_ms: Number($event.target.value)})"><option :value="1000">1 s</option><option :value="3000">3 s</option><option :value="10000">10 s</option><option :value="30000">30 s</option></select></label>
        <span class="spacer"></span><button class="btn" @click="run" :disabled="!data.status.enabled"><Icon name="sync" size="sm"/>Sync now</button><button class="btn primary" @click="editing = 'new'"><Icon name="plus" size="sm"/>Add pair</button></div></div>

    <div v-if="conflicts.length" class="card"><h2 style="color:var(--warning)">{{ conflicts.length }} conflict{{ conflicts.length > 1 ? 's' : '' }}</h2><p class="desc">Both copies changed since the last sync. Pick which one wins; the affected pair stays paused until all conflicts are resolved.</p>
      <table class="tbl"><tbody><tr v-for="c in conflicts" :key="c.pair_id + c.relative_path"><td><div class="mono" style="word-break:break-all">{{ c.relative_path }}</div><div class="small muted">{{ c.label }} · {{ c.detail }}</div></td>
        <td style="text-align:right;white-space:nowrap"><button class="btn sm" @click="resolve(c, 'keep_local')">Keep server</button> <button class="btn sm" @click="resolve(c, 'keep_remote')">Keep Telegram</button> <button class="btn sm" @click="resolve(c, 'keep_both')">Keep both</button></td></tr></tbody></table></div>

    <div v-if="!data.pairs.length" class="card empty"><div><div class="ill"><Icon name="sync" size="xl"/></div><h3>No sync pairs</h3><p>Map a folder on the server to a Telegram folder to back it up automatically.</p></div></div>
    <div v-for="p in data.pairs" :key="p.id" class="card">
      <div class="row"><Icon name="sync"/><h3 class="grow" style="margin:0">{{ p.label }}</h3><span :class="['badge', phase(p)[0]]">{{ p.is_active ? phase(p)[1] : 'Inactive' }}</span>
        <label class="switch" :title="p.is_active ? 'Deactivate' : 'Activate'"><input type="checkbox" :checked="p.is_active" @change="toggle(p)"><span></span></label></div>
      <div class="kv mt-16"><span class="muted">Server folder</span><span class="mono">{{ p.local_path }}</span><span class="muted">Telegram folder</span><span>{{ folderName(p.channel_id) }}</span>
        <span class="muted">Direction</span><span>{{ DIRECTION_LABEL[p.direction] }}{{ p.preferences.propagate_deletions ? ' · deletions propagate' : '' }}{{ p.encryption === 'vault' ? ' · vault-encrypted' : '' }}</span>
        <span class="muted">Files in sync</span><span>{{ p.synced_files }}<span v-if="p.conflicts" class="badge amber" style="margin-left:8px">{{ p.conflicts }} conflicts</span><span v-if="p.status.pending_ops" class="muted"> · {{ p.status.pending_ops }} pending</span></span>
        <template v-if="p.status.last_checked_at"><span class="muted">Last checked</span><span>{{ ago(p.status.last_checked_at) }}</span></template>
        <template v-if="p.status.last_error"><span class="muted">Last error</span><span style="color:var(--danger)">{{ p.status.last_error }}</span></template></div>
      <div class="row mt-16"><button class="btn sm" @click="previewing = p"><Icon name="eye" size="sm"/>Preview</button><button class="btn sm" @click="editing = p"><Icon name="edit" size="sm"/>Edit</button>
        <span class="spacer"></span><button class="btn sm danger" @click="remove(p)"><Icon name="trash" size="sm"/>Remove</button></div></div>

    <div class="card"><h2>Recent activity</h2><p v-if="!log.length" class="muted">Nothing yet.</p>
      <table v-else class="tbl"><tbody><tr v-for="l in log" :key="l.id"><td class="small muted" style="white-space:nowrap">{{ fmtDateTime(l.created_at) }}</td><td><span class="badge">{{ l.action.replace(/_/g, ' ') }}</span></td>
        <td class="mono" style="word-break:break-all">{{ l.relative_path }}</td><td class="small muted">{{ l.detail }}</td></tr></tbody></table></div>
    <PairEditor v-if="editing" :pair="editing === 'new' ? null : editing" :root="data.status.sync_root" @close="editing = null" @saved="saved"/>
    <PreviewModal v-if="previewing" :pair="previewing" @close="previewing = null"/>
  </div>`,
};

// =================================================================== storage
export const StoragePage = {
  components: { Icon },
  data: () => ({ s: null, dups: null, empty: null, bw: null, sys: null, tab: "overview" }),
  created() { this.load(); },
  computed: {
    maxFolder() { return Math.max(1, ...(this.s?.folders || []).map((f) => f.size_bytes)); },
    maxKind() { return Math.max(1, ...(this.s?.kinds || []).map((f) => f.size_bytes)); },
    maxDay() { return Math.max(1, ...(this.bw?.days || []).map((d) => d.up_bytes + d.down_bytes)); },
    wasted() { return (this.dups || []).reduce((a, d) => a + d.wasted_bytes, 0); },
  },
  methods: {
    async load() {
      try { [this.s, this.bw, this.sys] = await Promise.all([api("/api/storage/stats"), api("/api/bandwidth?days=30"), api("/api/system")]); } catch (e) { fail(e); }
    },
    async loadDups() { this.tab = "duplicates"; if (!this.dups) try { [this.dups, this.empty] = await Promise.all([api("/api/storage/duplicates"), api("/api/storage/empty-folders")]); } catch (e) { fail(e); } },
    open(f) { actions.open(f, [f]); },
    async removeDup(group) { await actions.remove(group.files.slice(1)); this.dups = null; this.loadDups(); },
  },
  setup() { return { fmtBytes, fmtDate, go, actions }; },
  template: `<div class="page" v-if="s">
    <div class="stats"><div class="stat"><div class="l">Stored on Telegram</div><div class="v">{{ fmtBytes(s.total_storage_used_bytes) }}</div></div>
      <div class="stat"><div class="l">Files</div><div class="v">{{ s.total_file_count.toLocaleString() }}</div></div>
      <div class="stat"><div class="l">Folders</div><div class="v">{{ s.folders.length }}</div></div>
      <div class="stat" v-if="bw"><div class="l">Transferred this week</div><div class="v">{{ fmtBytes(bw.week_used) }}</div><div v-if="bw.config.weekly_limit_gb" class="small muted">of {{ bw.config.weekly_limit_gb }} GB limit</div></div>
      <div class="stat" v-if="sys"><div class="l">Server data disk free</div><div class="v">{{ fmtBytes(sys.data_free_bytes) }}</div><div class="small muted">of {{ fmtBytes(sys.data_total_bytes) }}</div></div></div>
    <div v-if="!s.complete" class="callout warn" style="margin-bottom:16px"><Icon name="info"/>Some folders are still being indexed; totals will grow until indexing finishes.</div>
    <div class="tabs"><button :class="{on: tab === 'overview'}" @click="tab = 'overview'">Overview</button><button :class="{on: tab === 'largest'}" @click="tab = 'largest'">Largest files</button>
      <button :class="{on: tab === 'duplicates'}" @click="loadDups">Cleanup</button><button :class="{on: tab === 'bandwidth'}" @click="tab = 'bandwidth'">Bandwidth</button></div>
    <template v-if="tab === 'overview'">
      <div class="card"><h2>By folder</h2><div v-for="f in s.folders" :key="f.id" class="bar-row" style="cursor:pointer" @click="go('/folder/' + f.id)"><span class="truncate">{{ f.name }}</span><div class="bar"><span :style="{width: 100 * f.size_bytes / maxFolder + '%'}"></span></div><span class="muted" style="text-align:right">{{ fmtBytes(f.size_bytes) }}</span></div></div>
      <div class="card"><h2>By type</h2><div v-for="k in s.kinds" :key="k.kind" class="bar-row"><span style="text-transform:capitalize">{{ k.kind }} <span class="muted small">· {{ k.file_count }}</span></span><div class="bar"><span :class="'k-' + k.kind" :style="{width: 100 * k.size_bytes / maxKind + '%'}"></span></div><span class="muted" style="text-align:right">{{ fmtBytes(k.size_bytes) }}</span></div></div>
    </template>
    <div v-else-if="tab === 'largest'" class="card" style="padding:6px 10px"><table class="tbl"><tbody><tr v-for="f in s.largest" :key="f.folder_id + ':' + f.message_id" style="cursor:pointer" @click="open(f)">
      <td class="truncate" style="max-width:380px;font-weight:600">{{ f.name }}</td><td class="muted">{{ f.folder_name || '' }}</td><td>{{ fmtBytes(f.size) }}</td><td class="muted">{{ fmtDate(f.date) }}</td></tr></tbody></table></div>
    <template v-else-if="tab === 'duplicates'">
      <div v-if="!dups" class="row"><span class="spinner"></span>Looking for duplicates…</div>
      <template v-else>
        <div class="card"><h2>Duplicate files</h2><p class="desc">Files with the same original name and size. {{ dups.length ? fmtBytes(wasted) + ' could be reclaimed.' : 'None found.' }}</p>
          <div v-for="d in dups" :key="d.name + d.size" style="padding:10px 0;border-top:1px solid var(--border)"><div class="row"><b class="grow truncate">{{ d.name }}</b><span class="muted small">{{ d.count }} × {{ fmtBytes(d.size) }}</span><button class="btn sm" @click="removeDup(d)">Keep oldest, delete {{ d.count - 1 }}</button></div>
            <div v-for="f in d.files" :key="f.folder_id + ':' + f.message_id" class="small muted" style="margin-left:4px">{{ f.folder_name || 'Saved Messages' }} · {{ fmtDate(f.date) }}</div></div></div>
        <div class="card"><h2>Empty folders</h2><p v-if="!empty.length" class="desc" style="margin:0">None.</p><div v-for="f in empty" :key="f.id" class="row" style="padding:6px 0"><Icon name="folder" size="sm"/><span class="grow">{{ f.name }}</span><button class="btn sm" @click="go('/folder/' + f.id)">Open</button></div></div>
      </template></template>
    <div v-else-if="tab === 'bandwidth' && bw" class="card"><h2>Last 30 days</h2><p class="desc">Upload <span class="badge blue">■</span> and download <span class="badge green">■</span> traffic to Telegram.</p>
      <div v-if="!bw.days.length" class="muted">No traffic recorded yet.</div>
      <div v-else style="display:flex;align-items:flex-end;gap:4px;height:180px">
        <div v-for="d in bw.days" :key="d.day" :title="d.day + ' — up ' + fmtBytes(d.up_bytes) + ', down ' + fmtBytes(d.down_bytes)" style="flex:1;display:flex;flex-direction:column-reverse;height:100%;min-width:6px">
          <div :style="{height: 100 * d.up_bytes / maxDay + '%', background: 'var(--accent)', borderRadius: '3px 3px 0 0'}"></div><div :style="{height: 100 * d.down_bytes / maxDay + '%', background: 'var(--success)', borderRadius: '3px 3px 0 0'}"></div></div></div>
      <div class="row small muted mt-8" v-if="bw.days.length"><span>{{ bw.days[0].day }}</span><span class="spacer"></span><span>{{ bw.days[bw.days.length - 1].day }}</span></div></div>
  </div>`,
};

// =================================================================== settings
const TABS = [["general", "General"], ["telegram", "Telegram"], ["encryption", "Encryption"], ["network", "Network"], ["transfers", "Transfers"], ["integrations", "Integrations"], ["security", "Security"], ["activity", "Activity"]];

export const SettingsPage = {
  components: { Icon },
  data: () => ({ s: null, keys: [], activity: [], newKey: null, webdavToken: null, candidates: null,
    vaultForm: { pass: "", confirm: "", current: "", next: "", exportPass: "", recFile: null, recPass: "", recNew: "" },
    pw: { current: "", next: "", confirm: "" }, proxy: {}, limits: {}, bandwidth: {} }),
  computed: {
    tab() { return store.route.query.tab || "general"; }, tg() { return store.telegram || {}; }, vault() { return store.vault; }, prefs() { return store.prefs; },
  },
  watch: { tab: { immediate: true, handler(t) { if (t === "activity") this.loadActivity(); if (t === "integrations") this.loadKeys(); } } },
  created() { this.load(); },
  methods: {
    async load() {
      try {
        this.s = await api("/api/settings"); store.prefs = this.s.prefs;
        this.proxy = { ...this.s.proxy, password: null, secret: null }; this.limits = { ...this.s.transfers }; this.bandwidth = { ...this.s.bandwidth };
        store.vault = await api("/api/vault");
      } catch (e) { fail(e); }
    },
    setTab(t) { go("/settings?tab=" + t); },
    async savePrefs(patch) { try { store.prefs = await api("/api/settings/prefs", { method: "PUT", body: patch }); toast("Saved", "success"); } catch (e) { fail(e); } },
    async loadActivity() { try { this.activity = await api("/api/activity?limit=300"); } catch (e) { fail(e); } },
    async loadKeys() { try { this.keys = await api("/api/api-keys"); } catch (e) { fail(e); } },
    // telegram
    async tgLogout() { if (!(await confirmDialog("Sign out of Telegram?", "The server stops syncing and serving files until you sign in again. Your files stay on Telegram.", { danger: true, ok: "Sign out" }))) return;
      try { store.telegram = await api("/api/telegram/logout", { method: "POST" }); } catch (e) { fail(e); } },
    async findChannels() { try { this.candidates = await api("/api/folders/candidates"); } catch (e) { fail(e); } },
    async adopt(c) { try { await api(`/api/folders/adopt/${c.id}`, { method: "POST" }); toast(`Added “${c.title}”`, "success"); this.candidates = this.candidates.filter((x) => x.id !== c.id); loadFolders(); } catch (e) { fail(e); } },
    // vault
    async vaultCreate() {
      const v = this.vaultForm; if (v.pass !== v.confirm) return toast("Passphrases do not match", "error"); if (v.pass.length < 8) return toast("Use at least 8 characters", "error");
      try { store.vault = { ...store.vault, ...(await api("/api/vault/create", { method: "POST", body: { passphrase: v.pass } })) }; v.pass = v.confirm = ""; toast("Vault created and unlocked", "success"); } catch (e) { fail(e); }
    },
    async vaultChange() {
      const v = this.vaultForm;
      try { await api("/api/vault/change", { method: "POST", body: { current: v.current, new: v.next } }); v.current = v.next = ""; toast("Vault passphrase changed", "success"); } catch (e) { fail(e); }
    },
    async vaultExport() {
      try { const r = await api("/api/vault/export", { method: "POST", body: { passphrase: this.vaultForm.exportPass }, raw: true });
        const url = URL.createObjectURL(await r.blob()); const a = document.createElement("a"); a.href = url; a.download = "telegram-drive-recovery.tdrec"; a.click(); setTimeout(() => URL.revokeObjectURL(url), 5000);
        this.vaultForm.exportPass = ""; toast("Recovery bundle downloaded — store it somewhere safe", "success"); } catch (e) { fail(e); }
    },
    async vaultImport() {
      const v = this.vaultForm; const fd = new FormData(); fd.append("file", v.recFile); fd.append("recovery_passphrase", v.recPass); fd.append("new_passphrase", v.recNew);
      try { store.vault = { ...store.vault, ...(await api("/api/vault/import", { method: "POST", body: fd })) }; v.recPass = v.recNew = ""; v.recFile = null; toast("Vault restored", "success"); } catch (e) { fail(e); }
    },
    async vaultLock() { store.vault = { ...store.vault, ...(await api("/api/vault/lock", { method: "POST" })) }; },
    unlock() { ask({ type: "vault" }); },
    // network / transfers
    async saveProxy() { try { await api("/api/settings/proxy", { method: "PUT", body: this.proxy }); toast("Proxy saved — reconnecting to Telegram", "success"); this.load(); } catch (e) { fail(e); } },
    async saveLimits() { try { await api("/api/transfers-limits", { method: "PUT", body: this.limits }); toast("Saved", "success"); } catch (e) { fail(e); } },
    async saveBandwidth() { try { await api("/api/settings/bandwidth", { method: "PUT", body: this.bandwidth }); toast("Saved", "success"); } catch (e) { fail(e); } },
    // integrations
    async saveWebdav(patch) {
      const w = { ...this.s.webdav, ...patch };
      try { const r = await api("/api/settings/webdav", { method: "PUT", body: { enabled: w.enabled, write_enabled: w.write_enabled, username: w.username } }); if (r.token) this.webdavToken = r.token; this.load(); } catch (e) { fail(e); }
    },
    async regenWebdav() { if (!(await confirmDialog("Generate a new WebDAV password?", "Clients using the old password will stop working.", { ok: "Generate" }))) return;
      try { this.webdavToken = (await api("/api/settings/webdav/token", { method: "POST" })).token; this.load(); } catch (e) { fail(e); } },
    async createKey() { const name = await promptDialog("New API key", { label: "Name", placeholder: "Home automation", ok: "Next" }); if (!name) return;
      const read = await confirmDialog("Read-only key?", "Read-only keys can list and download but not upload, rename, move or delete. Choose Cancel for a full-access key.", { ok: "Read-only" });
      try { this.newKey = await api("/api/api-keys", { method: "POST", body: { name, scope: read ? "read" : "full" } }); this.loadKeys(); } catch (e) { fail(e); } },
    async deleteKey(k) { if (!(await confirmDialog(`Revoke “${k.name}”?`, "Applications using this key lose access immediately.", { danger: true, ok: "Revoke" }))) return;
      try { await api(`/api/api-keys/${k.id}`, { method: "DELETE" }); this.loadKeys(); } catch (e) { fail(e); } },
    // security
    async changePassword() {
      if (this.pw.next !== this.pw.confirm) return toast("Passwords do not match", "error");
      try { await api("/api/session/password", { method: "POST", body: { current: this.pw.current, new: this.pw.next } }); this.pw = { current: "", next: "", confirm: "" }; toast("Password changed; other browsers were signed out", "success"); } catch (e) { fail(e); }
    },
    copy(t) { copyText(t); toast("Copied", "success"); },
    uptime(s) { const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60); return (d ? d + "d " : "") + (h ? h + "h " : "") + m + "m"; },
  },
  setup() { return { TABS, fmtDateTime, ago, fmtBytes, store }; },
  template: `<div class="page" v-if="s">
    <div class="tabs"><button v-for="[k, l] in TABS" :key="k" :class="{on: tab === k}" @click="setTab(k)">{{ l }}</button></div>

    <template v-if="tab === 'general'">
      <div class="card"><h2>Files</h2><p class="desc">Defaults for new uploads and deletions.</p><div class="col gap-16">
        <label class="field">Trash<select class="input" :value="prefs.trash_days" @change="savePrefs({trash_days: Number($event.target.value)})"><option :value="0">Off — delete immediately</option><option :value="1">Keep for 1 day</option><option :value="7">Keep for 7 days</option><option :value="30">Keep for 30 days</option></select></label>
        <label class="field">Default protection<select class="input" :value="prefs.default_protection" @change="savePrefs({default_protection: $event.target.value})"><option value="standard">Standard</option><option value="vault" :disabled="!vault.exists">Encrypt with vault</option></select></label>
        <label class="field">Videos & audio<select class="input" :value="prefs.video_mode" @change="savePrefs({video_mode: $event.target.value})"><option value="media">Upload as streamable media with thumbnail</option><option value="file">Upload as plain files</option></select></label></div></div>
      <div class="card"><h2>Appearance</h2><p class="desc">Stored in this browser.</p><div class="seg"><button v-for="t in ['system','light','dark']" :key="t" :class="{on: store.theme === t}" @click="store.theme = t" style="text-transform:capitalize">{{ t }}</button></div></div>
      <div class="card"><h2>Server</h2><div class="kv"><span class="muted">Version</span><span>{{ s.server.version }}</span><span class="muted">Uptime</span><span>{{ uptime(s.server.uptime_s) }}</span>
        <span class="muted">Data directory</span><span class="mono">{{ s.server.data_dir }}</span><span class="muted">Sync root</span><span class="mono">{{ s.server.sync_root }}</span>
        <span class="muted">Video thumbnails</span><span>{{ s.server.ffmpeg ? 'ffmpeg available' : 'ffmpeg not found — video previews limited' }}</span></div></div>
    </template>

    <template v-else-if="tab === 'telegram'">
      <div class="card"><h2>Account</h2><div class="kv mt-16"><span class="muted">Status</span><span><span :class="['badge', tg.status === 'ready' ? 'green' : 'amber']">{{ tg.status }}</span></span>
        <template v-if="tg.me"><span class="muted">Signed in as</span><span>{{ [tg.me.first_name, tg.me.last_name].filter(Boolean).join(' ') }} <span class="muted">{{ tg.me.username ? '@' + tg.me.username : '' }} {{ tg.me.phone ? '· +' + tg.me.phone : '' }}</span></span></template>
        <template v-if="tg.error"><span class="muted">Last error</span><span style="color:var(--danger)">{{ tg.error }}</span></template></div>
        <div class="row mt-16"><button v-if="tg.status === 'ready'" class="btn danger" @click="tgLogout"><Icon name="logout" size="sm"/>Sign out of Telegram</button></div></div>
      <div class="card"><h2>Add existing channels</h2><p class="desc">Folders are channels whose title ends in “[TD]”. Use this to add other channels you administer.</p>
        <button v-if="!candidates" class="btn" @click="findChannels"><Icon name="search" size="sm"/>Find channels</button>
        <p v-else-if="!candidates.length" class="muted" style="margin:0">No other channels found.</p>
        <div v-for="c in candidates || []" :key="c.id" class="row" style="padding:6px 0;border-top:1px solid var(--border)"><Icon name="folder" size="sm"/><span class="grow truncate">{{ c.title }}</span><button class="btn sm" @click="adopt(c)">Add</button></div></div>
    </template>

    <template v-else-if="tab === 'encryption'">
      <div class="card"><div class="row"><div class="grow"><h2>Vault</h2><p class="desc" style="margin:0">Client-side encryption compatible with Telegram Drive's TDENC2 format (XChaCha20-Poly1305, Argon2id). Telegram only ever sees ciphertext.</p></div>
        <span v-if="vault.exists" :class="['badge', vault.unlocked ? 'green' : 'amber']"><Icon :name="vault.unlocked ? 'unlock' : 'lock'" size="sm"/>{{ vault.unlocked ? 'Unlocked' : 'Locked' }}</span></div>
        <form v-if="!vault.exists" class="col gap-16 mt-16" @submit.prevent="vaultCreate"><div class="callout warn"><Icon name="alert"/><span>If you lose the vault passphrase <b>and</b> the recovery bundle, encrypted files cannot be recovered by anyone.</span></div>
          <div class="row gap-16"><label class="field grow">Passphrase<input class="input" type="password" v-model="vaultForm.pass" autocomplete="new-password"></label><label class="field grow">Confirm<input class="input" type="password" v-model="vaultForm.confirm" autocomplete="new-password"></label></div>
          <div><button class="btn primary"><Icon name="shield" size="sm"/>Create vault</button></div></form>
        <div v-else class="col gap-16 mt-16"><div class="kv"><span class="muted">Created</span><span>{{ fmtDateTime(vault.created_at) }}</span><span class="muted">Encrypted files</span><span>{{ vault.encrypted_files ?? '—' }}</span></div>
          <div class="row"><button v-if="vault.unlocked" class="btn" @click="vaultLock"><Icon name="lock" size="sm"/>Lock now</button><button v-else class="btn primary" @click="unlock"><Icon name="unlock" size="sm"/>Unlock</button>
            <label class="field" style="flex-direction:row;align-items:center;margin-left:auto;gap:8px">Auto-lock after<select class="input" style="width:auto" :value="prefs.auto_lock_minutes" @change="savePrefs({auto_lock_minutes: Number($event.target.value)})"><option :value="0">Never</option><option :value="5">5 minutes</option><option :value="30">30 minutes</option><option :value="120">2 hours</option><option :value="1440">1 day</option></select></label></div></div></div>
      <template v-if="vault.exists">
        <form class="card" @submit.prevent="vaultChange"><h2>Change passphrase</h2><p class="desc">Existing files stay readable; only the vault file is re-encrypted.</p><div class="row gap-16"><label class="field grow">Current<input class="input" type="password" v-model="vaultForm.current"></label><label class="field grow">New (8+ characters)<input class="input" type="password" v-model="vaultForm.next" autocomplete="new-password"></label></div><button class="btn mt-16" :disabled="!vaultForm.current || vaultForm.next.length < 8">Change passphrase</button></form>
        <form class="card" @submit.prevent="vaultExport"><h2>Recovery bundle</h2><p class="desc">Download a TDREC2 bundle protected by a separate recovery passphrase. It also works with the Telegram Drive desktop app.</p><div class="row gap-16" style="align-items:flex-end"><label class="field grow">Recovery passphrase<input class="input" type="password" v-model="vaultForm.exportPass" autocomplete="new-password"></label><button class="btn" :disabled="vaultForm.exportPass.length < 8"><Icon name="download" size="sm"/>Download</button></div></form>
      </template>
      <form class="card" @submit.prevent="vaultImport"><h2>Restore from recovery bundle</h2><p class="desc">Import a .tdrec bundle (from this server or the desktop app). {{ vault.exists ? 'The current vault is archived first.' : '' }}</p>
        <div class="col gap-16"><input type="file" accept=".tdrec" @change="vaultForm.recFile = $event.target.files[0]"><div class="row gap-16"><label class="field grow">Recovery passphrase<input class="input" type="password" v-model="vaultForm.recPass"></label><label class="field grow">New vault passphrase<input class="input" type="password" v-model="vaultForm.recNew" autocomplete="new-password"></label></div>
          <div><button class="btn" :disabled="!vaultForm.recFile || !vaultForm.recPass || vaultForm.recNew.length < 8">Restore</button></div></div></form>
    </template>

    <template v-else-if="tab === 'network'">
      <form class="card" @submit.prevent="saveProxy"><div class="row"><div class="grow"><h2>Proxy</h2><p class="desc" style="margin:0">Route the Telegram connection through a SOCKS, HTTP or MTProto proxy.</p></div><label class="switch"><input type="checkbox" v-model="proxy.enabled"><span></span></label></div>
        <div class="col gap-16 mt-16" :style="{opacity: proxy.enabled ? 1 : .5}"><div class="row gap-16"><label class="field" style="width:160px">Type<select class="input" v-model="proxy.type"><option value="socks5">SOCKS5</option><option value="socks4">SOCKS4</option><option value="http">HTTP</option><option value="mtproxy">MTProxy</option></select></label>
          <label class="field grow">Host<input class="input" v-model="proxy.host"></label><label class="field" style="width:120px">Port<input class="input" type="number" v-model.number="proxy.port"></label></div>
          <div v-if="proxy.type === 'mtproxy'"><label class="field">Secret <span class="hint">{{ s.proxy.has_secret ? 'Leave blank to keep the saved secret' : 'Hex secret' }}</span><input class="input mono" v-model="proxy.secret"></label></div>
          <div v-else class="row gap-16"><label class="field grow">Username<input class="input" v-model="proxy.username" autocomplete="off"></label><label class="field grow">Password <span class="hint" v-if="s.proxy.has_password">Leave blank to keep</span><input class="input" type="password" v-model="proxy.password" autocomplete="new-password"></label></div></div>
        <button class="btn primary mt-16">Save and reconnect</button></form>
      <div class="card"><h2>Remote uploads</h2><label class="check"><input type="checkbox" :checked="prefs.url_allow_private" @change="savePrefs({url_allow_private: $event.target.checked})"><span><b>Allow private network addresses</b><br><span class="small muted">Lets “Upload from URL” fetch from LAN hosts such as 192.168.x.x. Leave off unless you trust everyone with access.</span></span></label></div>
    </template>

    <template v-else-if="tab === 'transfers'">
      <form class="card" @submit.prevent="saveLimits"><h2>Concurrency</h2><div class="row gap-16"><label class="field grow">Parallel uploads<input class="input" type="number" min="1" max="32" v-model.number="limits.upload"></label><label class="field grow">Parallel downloads<input class="input" type="number" min="1" max="32" v-model.number="limits.download"></label></div>
        <label class="check mt-16"><input type="checkbox" v-model="limits.strict_order"><span><b>Strict upload order</b><br><span class="small muted">Upload one file at a time in the order queued, so they appear in Telegram in sequence.</span></span></label><button class="btn primary mt-16">Save</button></form>
      <form class="card" @submit.prevent="saveBandwidth"><h2>Bandwidth</h2><p class="desc">0 means unlimited.</p><div class="row gap-16"><label class="field grow">Upload limit (KB/s)<input class="input" type="number" min="0" v-model.number="bandwidth.up_kbs"></label><label class="field grow">Download limit (KB/s)<input class="input" type="number" min="0" v-model.number="bandwidth.down_kbs"></label><label class="field grow">Weekly quota (GB)<input class="input" type="number" min="0" v-model.number="bandwidth.weekly_limit_gb"></label></div><button class="btn primary mt-16">Save</button></form>
    </template>

    <template v-else-if="tab === 'integrations'">
      <div class="card"><div class="row"><div class="grow"><h2>WebDAV</h2><p class="desc" style="margin:0">Mount your Drive in Finder, Windows Explorer, rclone or any WebDAV client. Each Telegram folder appears as a directory.</p></div><label class="switch"><input type="checkbox" :checked="s.webdav.enabled" @change="saveWebdav({enabled: $event.target.checked})"><span></span></label></div>
        <div v-if="s.webdav.enabled" class="col gap-16 mt-16"><div class="kv"><span class="muted">URL</span><div class="secret"><span class="grow">{{ s.webdav.url }}</span><button class="icon-btn" @click="copy(s.webdav.url)"><Icon name="copy" size="sm"/></button></div>
          <span class="muted">Username</span><span class="mono">{{ s.webdav.username }}</span><span class="muted">Password</span><div><div v-if="webdavToken" class="secret"><span class="grow">{{ webdavToken }}</span><button class="icon-btn" @click="copy(webdavToken)"><Icon name="copy" size="sm"/></button></div><span v-else class="muted small">Hidden. </span><button class="btn sm" @click="regenWebdav">Generate new password</button></div></div>
          <div v-if="webdavToken" class="callout warn"><Icon name="alert"/>Copy this password now; it is not shown again.</div>
          <label class="check"><input type="checkbox" :checked="s.webdav.write_enabled" @change="saveWebdav({write_enabled: $event.target.checked})"><span><b>Allow changes</b><br><span class="small muted">Upload, rename, move and delete through WebDAV. Read-only when off.</span></span></label></div></div>
      <div class="card"><div class="row"><div class="grow"><h2>REST API</h2><p class="desc" style="margin:0">Automate uploads and downloads with an <span class="mono">X-API-Key</span> header. <a :href="s.api.docs_url" target="_blank" rel="noopener">Interactive docs</a></p></div><button class="btn" @click="createKey"><Icon name="key" size="sm"/>New key</button></div>
        <div class="secret mt-16"><span class="grow">{{ s.api.base_url }}</span><button class="icon-btn" @click="copy(s.api.base_url)"><Icon name="copy" size="sm"/></button></div>
        <div v-if="newKey" class="callout warn mt-16" style="flex-direction:column"><b>Copy your new key now — it is not shown again.</b><div class="secret"><span class="grow">{{ newKey.key }}</span><button class="icon-btn" @click="copy(newKey.key)"><Icon name="copy" size="sm"/></button></div></div>
        <table v-if="keys.length" class="tbl mt-16"><thead><tr><th>Name</th><th>Key</th><th>Scope</th><th>Last used</th><th></th></tr></thead><tbody><tr v-for="k in keys" :key="k.id"><td>{{ k.name }}</td><td class="mono">{{ k.prefix }}…</td><td><span :class="['badge', k.scope === 'read' ? '' : 'blue']">{{ k.scope === 'read' ? 'Read-only' : 'Full' }}</span></td><td class="muted">{{ k.last_used_at ? ago(k.last_used_at) : 'Never' }}</td>
          <td style="text-align:right"><button class="icon-btn" @click="deleteKey(k)"><Icon name="trash"/></button></td></tr></tbody></table></div>
    </template>

    <template v-else-if="tab === 'security'">
      <form class="card" @submit.prevent="changePassword"><h2>Administrator password</h2>
        <p v-if="s.server.admin_from_env" class="desc">Managed by the <span class="mono">TGDRIVE_ADMIN_PASSWORD</span> environment variable.</p>
        <template v-else><p class="desc">Changing it signs out every other browser.</p><div class="col gap-16"><label class="field">Current password<input class="input" type="password" v-model="pw.current" autocomplete="current-password"></label>
          <div class="row gap-16"><label class="field grow">New password<input class="input" type="password" v-model="pw.next" autocomplete="new-password"></label><label class="field grow">Confirm<input class="input" type="password" v-model="pw.confirm" autocomplete="new-password"></label></div>
          <div><button class="btn primary" :disabled="!pw.current || pw.next.length < 8">Change password</button></div></div></template></form>
      <div class="card"><h2>Recommendations</h2><ul class="small" style="margin:0;padding-left:18px;line-height:1.8"><li>Expose this server only behind HTTPS (a reverse proxy such as Caddy, Traefik or nginx) and set <span class="mono">TGDRIVE_SECURE_COOKIES=true</span>.</li>
        <li>The Telegram session in the data volume grants full access to your account; back it up like a password.</li><li>Prefer read-only API keys and WebDAV for automation that only needs to download.</li></ul></div>
    </template>

    <template v-else-if="tab === 'activity'">
      <div class="card" style="padding:6px 10px"><p v-if="!activity.length" class="muted" style="padding:10px">No activity yet.</p><table v-else class="tbl"><tbody><tr v-for="a in activity" :key="a.id"><td class="small muted" style="white-space:nowrap;width:150px">{{ fmtDateTime(a.ts) }}</td>
        <td style="width:100px"><span :class="['badge', a.level === 'error' ? 'red' : a.level === 'warning' ? 'amber' : '']">{{ a.category }}</span></td><td>{{ a.message }}<div v-if="a.detail" class="small muted">{{ a.detail }}</div></td></tr></tbody></table></div>
    </template>
  </div>`,
};
