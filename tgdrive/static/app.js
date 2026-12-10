import { createApp, reactive, computed, watch, nextTick } from "/static/vendor/vue.esm-browser.prod.js";
import { api, on, connectEvents, disconnectEvents, live, uploads, queueUpload, cancelUpload, fmtBytes, fmtDate,
  fmtDateTime, fmtDuration, ago, KIND_ICON, fileUrl, thumbUrl, copyText, Icon } from "/static/lib.js";
import { SyncPage, StoragePage, SettingsPage, SharesPage, TrashPage, AuthScreen, TelegramSetup } from "/static/pages.js";

// =================================================================== store
export const store = reactive({
  session: null, telegram: null, vault: { exists: false, unlocked: false },
  folders: [], groups: [], transfers: {}, toasts: [], route: parseRoute(), theme: localStorage.getItem("tgd-theme") || "system",
  view: localStorage.getItem("tgd-view") || "grid", tile: Number(localStorage.getItem("tgd-tile") || 172),
  sidebarOpen: false, showTransfers: false, dialog: null, viewer: null, menu: null, prefs: {}, dragging: false,
  filesVersion: 0, syncStatus: null,
});

function parseRoute() {
  const [path, qs] = (location.hash.slice(1) || "/folder/0").split("?");
  const parts = path.split("/").filter(Boolean);
  return { name: parts[0] || "folder", id: parts[1] != null ? Number(parts[1]) : null, query: Object.fromEntries(new URLSearchParams(qs || "")) };
}
window.addEventListener("hashchange", () => { store.route = parseRoute(); store.sidebarOpen = false; });
export function go(hash) { location.hash = hash; }

export function toast(message, level = "info", ms = 4200) {
  const t = { id: Math.random(), message, level };
  store.toasts.push(t);
  setTimeout(() => { store.toasts = store.toasts.filter((x) => x !== t); }, ms);
}
export function fail(e) { toast(e?.message || String(e), "error", 6000); }

export function ask(opts) { return new Promise((resolve) => { store.dialog = { ...opts, resolve }; }); }
export const confirmDialog = (title, message, { danger = false, ok = "Confirm" } = {}) => ask({ type: "confirm", title, message, danger, ok });
export const promptDialog = (title, { value = "", label = "", placeholder = "", ok = "Save", inputType = "text" } = {}) =>
  ask({ type: "prompt", title, value, label, placeholder, ok, inputType });

export async function loadFolders() {
  const d = await api("/api/folders");
  store.folders = d.folders; store.groups = d.groups;
}
export function folderName(id) { return id === 0 ? "Saved Messages" : (store.folders.find((f) => f.id === id)?.name || "Folder"); }

function applyTheme() {
  const dark = store.theme === "dark" || (store.theme === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  localStorage.setItem("tgd-theme", store.theme);
}
watch(() => store.theme, applyTheme);
watch(() => store.view, (v) => localStorage.setItem("tgd-view", v));
watch(() => store.tile, (v) => localStorage.setItem("tgd-tile", v));

// live events
on("transfer", (j) => { store.transfers[j.id] = j; });
on("transfer.progress", (p) => { const j = store.transfers[p.id]; if (j) Object.assign(j, p, { progress: p.total_bytes ? Math.round(100 * p.transferred_bytes / p.total_bytes) : 0 }); });
on("transfers.cleared", () => refreshTransfers());
on("folders.changed", () => loadFolders().catch(() => {}));
on("files.changed", () => { store.filesVersion++; });
on("folder.scan", (s) => { const f = store.folders.find((x) => x.id === s.folder_id); if (f) f.scanning = s.state === "running"; if (s.state === "idle") loadFolders().catch(() => {}); });
on("auth", (s) => { store.telegram = { ...store.telegram, ...s }; if (s.status === "ready") store.onboarding = false; });
on("telegram.ready", () => { loadFolders().catch(() => {}); });
on("vault", (v) => { store.vault = { ...store.vault, ...v }; });
on("toast", (t) => toast(t.message, t.level));
on("sync.status", () => { store.syncStatusTick = (store.syncStatusTick || 0) + 1; });
on("hello", (d) => { store.telegram = { ...store.telegram, ...d.telegram }; store.vault = { ...store.vault, ...d.vault }; });
window.addEventListener("tgd:unauthorized", () => { store.session = { ...store.session, authenticated: false }; disconnectEvents(); });

export async function refreshTransfers() {
  const d = await api("/api/transfers");
  store.transfers = Object.fromEntries(d.items.map((j) => [j.id, j]));
}

// =================================================================== small components
const Modal = {
  components: { Icon }, props: { title: String, wide: Boolean }, emits: ["close"],
  template: `<div class="overlay" @mousedown.self="$emit('close')"><div :class="['modal', {wide}]" role="dialog" aria-modal="true">
    <div class="modal-head"><h2>{{ title }}</h2><button class="icon-btn" @click="$emit('close')" aria-label="Close"><Icon name="x"/></button></div>
    <div class="modal-body"><slot/></div><div class="modal-foot"><slot name="foot"/></div></div></div>`,
};

const FileIcon = {
  components: { Icon }, props: { kind: String, small: Boolean },
  computed: { icon() { return KIND_ICON[this.kind] || "file"; } },
  template: `<div :class="['ficon', 'k-' + (kind || 'document'), {sm: small}]"><Icon :name="icon"/></div>`,
};

const Thumb = {
  components: { FileIcon }, props: { file: Object, mini: Boolean },
  data: () => ({ failed: false }),
  computed: { hasThumb() { return !this.failed && this.file.has_thumb && !this.file.encrypted; } },
  template: `<img v-if="hasThumb" :class="{mini}" :src="'/api/files/' + file.folder_id + '/' + file.message_id + '/thumb'" loading="lazy" alt="" @error="failed = true" @load="e => { if (!e.target.naturalWidth) failed = true }">
    <FileIcon v-else :kind="file.kind" :small="mini"/>`,
};

// =================================================================== dialogs
const DialogHost = {
  components: { Modal, Icon },
  data: () => ({ value: "" }),
  computed: { d() { return store.dialog; } },
  watch: { d(v) { if (v) { this.value = v.value || ""; nextTick(() => this.$refs.input?.select?.()); } } },
  methods: {
    close(result) { const d = store.dialog; store.dialog = null; d?.resolve(result); },
    submit() { this.close(this.d.type === "prompt" ? this.value : true); },
  },
  template: `<Modal v-if="d && (d.type === 'confirm' || d.type === 'prompt')" :title="d.title" @close="close(null)">
      <p v-if="d.message" class="muted" style="margin-top:0">{{ d.message }}</p>
      <form v-if="d.type === 'prompt'" @submit.prevent="submit"><label class="field">{{ d.label }}
        <input ref="input" class="input" v-model="value" :placeholder="d.placeholder" :type="d.inputType" autofocus></label></form>
      <template #foot><button class="btn" @click="close(null)">Cancel</button>
        <button :class="['btn', d.danger ? 'danger solid' : 'primary']" @click="submit">{{ d.ok }}</button></template>
    </Modal>
    <FolderPicker v-else-if="d && d.type === 'folder'" :d="d" @close="close"/>
    <ShareDialog v-else-if="d && d.type === 'share'" :d="d" @close="close"/>
    <UploadUrlDialog v-else-if="d && d.type === 'url'" :d="d" @close="close"/>
    <ServerImportDialog v-else-if="d && d.type === 'server'" :d="d" @close="close"/>
    <UploadOptionsDialog v-else-if="d && d.type === 'upload-options'" :d="d" @close="close"/>
    <VaultDialog v-else-if="d && d.type === 'vault'" :d="d" @close="close"/>
    <FileInfoDialog v-else-if="d && d.type === 'info'" :d="d" @close="close"/>`,
};

const FolderPicker = {
  components: { Modal, Icon }, props: ["d"], emits: ["close"],
  data: () => ({ selected: null }),
  computed: { folders() { return store.folders.filter((f) => f.id !== this.d.exclude); } },
  template: `<Modal :title="d.title" @close="$emit('close', null)">
    <div class="col" style="max-height:50vh;overflow:auto;gap:2px">
      <div v-for="f in folders" :key="f.id" :class="['nav-item', {active: selected === f.id}]" @click="selected = f.id" @dblclick="$emit('close', f.id)">
        <Icon :name="f.id === 0 ? 'home' : 'folder'"/><span class="truncate">{{ f.name }}</span><span class="count">{{ f.file_count }}</span></div>
    </div>
    <template #foot><button class="btn" @click="$emit('close', null)">Cancel</button>
      <button class="btn primary" :disabled="selected === null" @click="$emit('close', selected)">{{ d.ok || 'Select' }}</button></template></Modal>`,
};

const ShareDialog = {
  components: { Modal, Icon }, props: ["d"], emits: ["close"],
  data: () => ({ password: "", expires: "168", maxDownloads: "", result: null, busy: false }),
  methods: {
    async create() {
      this.busy = true;
      try {
        this.result = await api("/api/shares", { method: "POST", body: { folder_id: this.d.file.folder_id, message_id: this.d.file.message_id,
          password: this.password || null, expires_hours: this.expires ? Number(this.expires) : null, max_downloads: this.maxDownloads ? Number(this.maxDownloads) : null } });
        copyText(this.result.url); toast("Link copied to clipboard", "success");
      } catch (e) { fail(e); } finally { this.busy = false; }
    },
  },
  template: `<Modal title="Share link" @close="$emit('close', result)">
    <p class="muted" style="margin-top:0">Anyone with the link can download <b>{{ d.file.name }}</b> from this server.</p>
    <div v-if="!result" class="col gap-16">
      <label class="field">Password <span class="hint">Optional, 4–128 characters</span><input class="input" type="password" v-model="password" autocomplete="new-password"></label>
      <div class="row gap-16"><label class="field grow">Expires<select class="input" v-model="expires"><option value="1">In 1 hour</option><option value="24">In 1 day</option><option value="168">In 7 days</option><option value="720">In 30 days</option><option value="">Never</option></select></label>
      <label class="field grow">Download limit<input class="input" type="number" min="1" v-model="maxDownloads" placeholder="Unlimited"></label></div>
    </div>
    <div v-else class="col"><div class="secret"><span class="grow">{{ result.url }}</span><button class="icon-btn" @click="copy"><Icon name="copy"/></button></div>
      <span class="small muted">Manage links under Shared links.</span></div>
    <template #foot><button class="btn" @click="$emit('close', result)">{{ result ? 'Done' : 'Cancel' }}</button>
      <button v-if="!result" class="btn primary" :disabled="busy" @click="create"><Icon name="link"/>Create link</button></template></Modal>`,
  created() { this.copy = () => { copyText(this.result.url); toast("Copied", "success"); }; },
};

const ProtectionFields = {
  props: ["modelValue"], emits: ["update:modelValue"],
  computed: { o() { return this.modelValue; }, vault() { return store.vault; } },
  template: `<div class="col gap-16">
    <label class="field">Protection
      <select class="input" v-model="o.protection">
        <option value="standard">Standard (Telegram stores the file as-is)</option>
        <option value="vault" :disabled="!vault.exists">Encrypt with vault {{ vault.exists ? '' : '(create a vault first)' }}</option>
        <option value="passphrase">Encrypt with a file passphrase</option>
        <option value="vault_and_passphrase" :disabled="!vault.exists">Vault + file passphrase</option>
      </select></label>
    <label v-if="o.protection.includes('passphrase')" class="field">File passphrase<input class="input" type="password" v-model="o.passphrase" autocomplete="new-password"></label>
    <label class="field">Videos & audio<select class="input" v-model="o.video_mode"><option value="media">Send as streamable media (with preview)</option><option value="file">Send as plain file</option></select></label>
  </div>`,
};

const UploadOptionsDialog = {
  components: { Modal, ProtectionFields }, props: ["d"], emits: ["close"],
  data() { return { o: { protection: store.prefs.default_protection || "standard", passphrase: "", video_mode: store.prefs.video_mode || "media" } }; },
  template: `<Modal :title="'Upload ' + d.count + (d.count === 1 ? ' file' : ' files')" @close="$emit('close', null)">
    <p class="muted" style="margin-top:0">To {{ d.folder }}</p><ProtectionFields v-model="o"/>
    <template #foot><button class="btn" @click="$emit('close', null)">Cancel</button><button class="btn primary" @click="$emit('close', o)">Upload</button></template></Modal>`,
};

const UploadUrlDialog = {
  components: { Modal, ProtectionFields }, props: ["d"], emits: ["close"],
  data() { return { url: "", name: "", o: { protection: store.prefs.default_protection || "standard", passphrase: "", video_mode: store.prefs.video_mode || "media" } }; },
  methods: { async submit() {
    try { await api("/api/uploads/url", { method: "POST", body: { url: this.url, folder_id: this.d.folderId, name: this.name || null, options: this.o } });
      toast("Remote upload queued", "success"); store.showTransfers = true; this.$emit("close", true); } catch (e) { fail(e); } } },
  template: `<Modal title="Upload from URL" @close="$emit('close', null)">
    <div class="col gap-16"><p class="muted" style="margin:0">The server downloads the file and uploads it to {{ d.folder }}. Up to 2 GB.</p>
      <label class="field">URL<input class="input" v-model="url" placeholder="https://example.com/file.zip" autofocus></label>
      <label class="field">File name <span class="hint">Optional; detected automatically</span><input class="input" v-model="name"></label>
      <ProtectionFields v-model="o"/></div>
    <template #foot><button class="btn" @click="$emit('close', null)">Cancel</button><button class="btn primary" :disabled="!url" @click="submit">Queue upload</button></template></Modal>`,
};

const ServerImportDialog = {
  components: { Modal, Icon, ProtectionFields }, props: ["d"], emits: ["close"],
  data() { return { path: "", data: null, picked: [], deleteSource: false, o: { protection: store.prefs.default_protection || "standard", passphrase: "", video_mode: store.prefs.video_mode || "media" } }; },
  async created() { this.load(""); },
  methods: {
    async load(p) { try { this.data = await api("/api/server-files?path=" + encodeURIComponent(p)); this.path = this.data.path; this.picked = []; } catch (e) { fail(e); } },
    up() { const parts = this.path.split("/").filter(Boolean); parts.pop(); this.load(parts.join("/")); },
    toggle(e) { const i = this.picked.indexOf(e.path); i >= 0 ? this.picked.splice(i, 1) : this.picked.push(e.path); },
    async submit() {
      try { const r = await api("/api/uploads/server", { method: "POST", body: { paths: this.picked, folder_id: this.d.folderId, delete_source: this.deleteSource, options: this.o } });
        toast(`${r.jobs.length} upload(s) queued`, "success"); store.showTransfers = true; this.$emit("close", true); } catch (e) { fail(e); } },
  },
  template: `<Modal title="Import from server" wide @close="$emit('close', null)">
    <p class="muted" style="margin-top:0">Upload files already on the server (inside <span class="mono">{{ data?.root }}</span>) to {{ d.folder }}.</p>
    <div class="row" style="margin-bottom:8px"><button class="btn sm" :disabled="!path" @click="up"><Icon name="chevron-left" size="sm"/>Up</button><span class="mono truncate">/{{ path }}</span></div>
    <div class="list" style="max-height:38vh;overflow:auto">
      <div v-if="data && !data.entries.length" class="empty" style="padding:30px">Empty folder</div>
      <div v-for="e in data?.entries || []" :key="e.path" :class="['list-row', {selected: picked.includes(e.path)}]" style="grid-template-columns:34px 1fr 110px" @click="toggle(e)" @dblclick="e.is_dir && load(e.path)">
        <div :class="['cb', {on: picked.includes(e.path)}]"><Icon v-if="picked.includes(e.path)" name="check" size="sm"/></div>
        <div class="nm"><Icon :name="e.is_dir ? 'folder' : 'file'"/><span class="truncate">{{ e.name }}</span></div>
        <span class="muted small">{{ e.is_dir ? 'Folder' : fmtBytes(e.size) }}</span></div>
    </div>
    <div class="mt-16"><ProtectionFields v-model="o"/></div>
    <label class="check mt-16"><input type="checkbox" v-model="deleteSource"><span>Delete files from the server after a successful upload</span></label>
    <template #foot><button class="btn" @click="$emit('close', null)">Cancel</button><button class="btn primary" :disabled="!picked.length" @click="submit">Upload {{ picked.length || '' }}</button></template></Modal>`,
  setup() { return { fmtBytes }; },
};

const VaultDialog = {
  components: { Modal }, props: ["d"], emits: ["close"],
  data: () => ({ pass: "", busy: false, error: "" }),
  methods: { async submit() {
    this.busy = true; this.error = "";
    try { store.vault = await api("/api/vault/unlock", { method: "POST", body: { passphrase: this.pass } }); toast("Vault unlocked", "success"); this.$emit("close", true); }
    catch (e) { this.error = e.message; } finally { this.busy = false; } } },
  template: `<Modal title="Unlock vault" @close="$emit('close', null)">
    <form @submit.prevent="submit" class="col"><p class="muted" style="margin-top:0">{{ d.reason || 'Encrypted files are decrypted on this server while the vault is unlocked.' }}</p>
      <label class="field">Vault passphrase<input class="input" type="password" v-model="pass" autofocus autocomplete="current-password"></label>
      <div v-if="error" class="error-text">{{ error }}</div></form>
    <template #foot><button class="btn" @click="$emit('close', null)">Cancel</button><button class="btn primary" :disabled="busy || !pass" @click="submit">Unlock</button></template></Modal>`,
};

const FileInfoDialog = {
  components: { Modal }, props: ["d"], emits: ["close"],
  setup() { return { fmtBytes, fmtDateTime, fmtDuration, folderName }; },
  template: `<Modal title="Details" @close="$emit('close')"><div class="kv">
    <span class="muted">Name</span><span style="word-break:break-all">{{ d.file.name }}</span>
    <span class="muted">Folder</span><span>{{ folderName(d.file.folder_id) }}</span>
    <span class="muted">Size</span><span>{{ fmtBytes(d.file.size) }} <span class="muted small">({{ d.file.size.toLocaleString() }} bytes)</span></span>
    <span class="muted">Type</span><span>{{ d.file.mime_type }}</span>
    <span class="muted">Uploaded</span><span>{{ fmtDateTime(d.file.date) }}</span>
    <template v-if="d.file.edit_date"><span class="muted">Edited</span><span>{{ fmtDateTime(d.file.edit_date) }}</span></template>
    <template v-if="d.file.width"><span class="muted">Dimensions</span><span>{{ d.file.width }} × {{ d.file.height }}</span></template>
    <template v-if="d.file.duration"><span class="muted">Duration</span><span>{{ fmtDuration(d.file.duration) }}</span></template>
    <template v-if="d.file.uploaded_name && d.file.uploaded_name !== d.file.name"><span class="muted">Original name</span><span>{{ d.file.uploaded_name }}</span></template>
    <span class="muted">Encryption</span><span>{{ d.file.encrypted ? 'TDENC2 envelope' + (d.file.unlocked ? ' (unlocked)' : ' (locked)') : 'None' }}</span>
    <span class="muted">Message ID</span><span class="mono">{{ d.file.message_id }}</span></div>
    <template #foot><button class="btn" @click="$emit('close')">Close</button></template></Modal>`,
};
DialogHost.components = { ...DialogHost.components, FolderPicker, ShareDialog, UploadUrlDialog, ServerImportDialog, UploadOptionsDialog, VaultDialog, FileInfoDialog };

// =================================================================== context menu
const ContextMenu = {
  components: { Icon },
  computed: { m() { return store.menu; }, style() {
    const x = Math.min(this.m.x, innerWidth - 230), y = Math.min(this.m.y, innerHeight - this.m.items.length * 36 - 20);
    return { left: x + "px", top: Math.max(8, y) + "px" }; } },
  methods: { pick(it) { store.menu = null; it.action(); } },
  template: `<div v-if="m" class="overlay" style="background:transparent;backdrop-filter:none" @mousedown.self="store.menu = null" @contextmenu.prevent="store.menu = null">
    <div class="menu" :style="style"><template v-for="(it, i) in m.items" :key="i"><hr v-if="it === '-'"><button v-else :class="{danger: it.danger}" @click="pick(it)"><Icon :name="it.icon" size="sm"/>{{ it.label }}</button></template></div></div>`,
  setup() { return { store }; },
};
export function openMenu(e, items) { e.preventDefault(); e.stopPropagation(); store.menu = { x: e.clientX, y: e.clientY, items: items.filter(Boolean) }; }

// =================================================================== file actions
export const actions = {
  async download(files) {
    if (files.length === 1) { const a = document.createElement("a"); a.href = fileUrl(files[0], "?download=1"); a.click(); return; }
    try { const r = await api("/api/zip", { method: "POST", body: { items: files.map(ref), name: "Telegram Drive.zip" } }); location.href = r.url; } catch (e) { fail(e); }
  },
  async rename(f) {
    const name = await promptDialog("Rename", { value: f.name, label: "New name" });
    if (!name || name === f.name) return;
    try { await api(`/api/files/${f.folder_id}/${f.message_id}`, { method: "PATCH", body: { name } }); toast("Renamed", "success"); store.filesVersion++; } catch (e) { fail(e); }
  },
  async moveOrCopy(files, action) {
    const target = await ask({ type: "folder", title: action === "move" ? "Move to…" : "Copy to…", ok: action === "move" ? "Move here" : "Copy here", exclude: action === "move" && files.length ? files[0].folder_id : undefined });
    if (target == null) return;
    try { await api("/api/files/action", { method: "POST", body: { action, items: files.map(ref), target_folder_id: target } });
      toast(`${files.length} file(s) ${action === "move" ? "moved" : "copied"}`, "success"); store.filesVersion++; loadFolders(); } catch (e) { fail(e); }
  },
  async remove(files, permanent = false) {
    const trash = store.prefs.trash_days > 0 && !permanent;
    const ok = await confirmDialog(trash ? "Move to trash?" : "Delete permanently?",
      trash ? `${files.length} file(s) will be deleted from Telegram after ${store.prefs.trash_days} days.` : `${files.length} file(s) will be deleted from Telegram. This cannot be undone.`,
      { danger: true, ok: trash ? "Move to trash" : "Delete" });
    if (!ok) return;
    try { await api("/api/files/action", { method: "POST", body: { action: "delete", items: files.map(ref), permanent } }); toast(trash ? "Moved to trash" : "Deleted", "success"); store.filesVersion++; loadFolders(); } catch (e) { fail(e); }
  },
  async favorite(files, on) { try { await api("/api/files/action", { method: "POST", body: { action: on ? "favorite" : "unfavorite", items: files.map(ref) } }); store.filesVersion++; } catch (e) { fail(e); } },
  share(f) { if (f.encrypted) return toast("Encrypted files cannot be shared publicly", "error"); ask({ type: "share", file: f }); },
  info(f) { ask({ type: "info", file: f }); },
  async toServer(files) {
    const dir = await promptDialog("Save to server", { value: "downloads", label: `Directory inside the server's sync root` });
    if (!dir) return;
    try { await api("/api/files/download-to-server", { method: "POST", body: { items: files.map(ref), target_dir: dir } }); toast("Download queued", "success"); store.showTransfers = true; } catch (e) { fail(e); }
  },
  open(f, list) {
    if (f.encrypted && !f.unlocked) { ask({ type: "vault", reason: "Unlock the vault to open this encrypted file." }); return; }
    store.viewer = { file: f, list: list || [f] };
  },
};
function ref(f) { return { folder_id: f.folder_id, message_id: f.message_id }; }

export function fileMenu(e, f, selection, list) {
  const many = selection.length > 1 ? selection : [f];
  openMenu(e, [
    many.length === 1 && { icon: "eye", label: "Open", action: () => actions.open(f, list) },
    { icon: "download", label: many.length > 1 ? `Download ${many.length} as ZIP` : "Download", action: () => actions.download(many) },
    many.length === 1 && !f.encrypted && { icon: "link", label: "Share link…", action: () => actions.share(f) },
    "-",
    many.length === 1 && !f.encrypted && { icon: "edit", label: "Rename", action: () => actions.rename(f) },
    { icon: "move", label: "Move to…", action: () => actions.moveOrCopy(many, "move") },
    { icon: "copy", label: "Copy to…", action: () => actions.moveOrCopy(many, "copy") },
    { icon: "star", label: f.favorite ? "Remove from favorites" : "Add to favorites", action: () => actions.favorite(many, !f.favorite) },
    { icon: "server", label: "Save to server…", action: () => actions.toServer(many) },
    many.length === 1 && { icon: "info", label: "Details", action: () => actions.info(f) },
    "-",
    { icon: "trash", label: "Delete", danger: true, action: () => actions.remove(many) },
  ]);
}

// =================================================================== file browser
const FileTile = {
  components: { Icon, Thumb }, props: ["f", "selected"],
  setup() { return { fmtBytes, fmtDate, fmtDuration }; },
  template: `<div :class="['tile', {selected}]" :title="f.name">
    <div class="sel" @click.stop="$emit('toggle', $event)"><Icon v-if="selected" name="check" size="sm"/></div>
    <span v-if="f.favorite" class="fav"><Icon name="star" size="sm"/></span>
    <div class="thumb"><Thumb :file="f"/><span v-if="f.duration && f.kind === 'video'" class="duration">{{ fmtDuration(f.duration) }}</span>
      <span v-if="f.position && f.play_duration" class="progress-line" :style="{width: Math.min(100, 100 * f.position / f.play_duration) + '%'}"></span></div>
    <div class="meta"><div class="name truncate">{{ f.name }}</div>
      <div class="sub"><span>{{ fmtBytes(f.size) }}</span><span>·</span><span>{{ fmtDate(f.date) }}</span><span v-if="f.encrypted" :title="f.unlocked ? 'Encrypted (unlocked)' : 'Encrypted (locked)'"><Icon :name="f.unlocked ? 'unlock' : 'lock'" size="sm"/></span></div></div></div>`,
};

const FileBrowser = {
  components: { Icon, Thumb, FileTile },
  props: { source: Object, title: String, emptyText: String, showFolder: Boolean, allowUpload: Boolean },
  data: () => ({ items: [], total: 0, loading: true, selected: new Set(), lastIndex: null, sort: localStorage.getItem("tgd-sort") || "date", order: localStorage.getItem("tgd-order") || "desc", kind: "", limit: 200 }),
  computed: {
    store: () => store,
    selection() { return this.items.filter((f) => this.selected.has(key(f))); },
    kinds: () => [["", "All"], ["image", "Images"], ["video", "Videos"], ["audio", "Audio"], ["document", "Documents"], ["pdf", "PDF"], ["archive", "Archives"], ["encrypted", "Encrypted"]],
  },
  watch: {
    source: { handler() { this.selected = new Set(); this.kind = ""; this.limit = 200; this.load(); }, deep: true },
    "store.filesVersion"() { this.load(true); },
    sort(v) { localStorage.setItem("tgd-sort", v); this.load(); }, order(v) { localStorage.setItem("tgd-order", v); this.load(); },
    kind() { this.load(); },
  },
  created() { this.load(); this.onKey = (e) => this.key(e); window.addEventListener("keydown", this.onKey); },
  unmounted() { window.removeEventListener("keydown", this.onKey); },
  methods: {
    async load(quiet = false) {
      if (!quiet) this.loading = true;
      try {
        if (this.source.endpoint) { const d = await api(this.source.endpoint); this.items = d; this.total = d.length; }
        else {
          const p = new URLSearchParams({ sort: this.sort, order: this.order, limit: this.limit });
          for (const [k, v] of Object.entries(this.source.params || {})) if (v !== undefined && v !== null && v !== "") p.set(k, v);
          if (this.kind) p.set("kind", this.kind);
          const d = await api("/api/files?" + p); this.items = d.items; this.total = d.total;
        }
        const keys = new Set(this.items.map(key)); this.selected = new Set([...this.selected].filter((k) => keys.has(k)));
      } catch (e) { if (!quiet) fail(e); } finally { this.loading = false; }
    },
    more() { this.limit += 400; this.load(true); },
    click(f, i, e) {
      if (e.shiftKey && this.lastIndex !== null) { const [a, b] = [Math.min(i, this.lastIndex), Math.max(i, this.lastIndex)]; for (let x = a; x <= b; x++) this.selected.add(key(this.items[x])); this.selected = new Set(this.selected); return; }
      if (e.metaKey || e.ctrlKey || this.selected.size) { this.toggle(f, i); return; }
      actions.open(f, this.items);
    },
    toggle(f, i) { const k = key(f); this.selected.has(k) ? this.selected.delete(k) : this.selected.add(k); this.selected = new Set(this.selected); this.lastIndex = i; },
    selectAll() { this.selected = this.selected.size === this.items.length ? new Set() : new Set(this.items.map(key)); },
    menu(e, f) { if (!this.selected.has(key(f))) this.selected = new Set([key(f)]); fileMenu(e, f, this.selection, this.items); },
    setSort(col) { if (this.sort === col) this.order = this.order === "asc" ? "desc" : "asc"; else { this.sort = col; this.order = col === "name" ? "asc" : "desc"; } },
    key(e) {
      if (store.viewer || store.dialog || ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
      if ((e.metaKey || e.ctrlKey) && e.key === "a") { e.preventDefault(); this.selected = new Set(this.items.map(key)); }
      else if (e.key === "Escape") this.selected = new Set();
      else if (e.key === "Delete" && this.selection.length) actions.remove(this.selection);
    },
    dragStart(e, f) { if (!this.selected.has(key(f))) this.selected = new Set([key(f)]); e.dataTransfer.setData("application/x-tgd-files", JSON.stringify(this.selection.map(ref))); e.dataTransfer.effectAllowed = "move"; },
    clear() { this.selected = new Set(); },
  },
  setup() { return { actions, fmtBytes, fmtDate, folderName }; },
  template: `<div>
    <div v-if="selection.length" class="selbar">
      <button class="icon-btn" @click="clear" title="Clear selection"><Icon name="x"/></button><span>{{ selection.length }} selected</span><span class="spacer"></span>
      <button class="btn sm" @click="actions.download(selection)"><Icon name="download" size="sm"/>Download</button>
      <button class="btn sm" @click="actions.moveOrCopy(selection, 'move')"><Icon name="move" size="sm"/>Move</button>
      <button class="btn sm" @click="actions.moveOrCopy(selection, 'copy')"><Icon name="copy" size="sm"/>Copy</button>
      <button class="btn sm" @click="actions.favorite(selection, true)"><Icon name="star" size="sm"/>Favorite</button>
      <button class="btn sm danger" @click="actions.remove(selection)"><Icon name="trash" size="sm"/>Delete</button>
    </div>
    <div v-else-if="!source.endpoint" class="toolbar">
      <div class="chips"><button v-for="[k, l] in kinds" :key="k" :class="['chip', {on: kind === k}]" @click="kind = k">{{ l }}</button></div>
      <span class="spacer"></span><span class="muted small">{{ total.toLocaleString() }} files</span>
      <select class="input" style="width:auto;height:32px" v-model="sort"><option value="date">Date</option><option value="name">Name</option><option value="size">Size</option><option value="kind">Type</option></select>
      <button class="icon-btn" @click="order = order === 'asc' ? 'desc' : 'asc'" :title="order === 'asc' ? 'Ascending' : 'Descending'"><Icon :name="order === 'asc' ? 'chevron-down' : 'chevron-down'" :style="order === 'asc' ? 'transform:rotate(180deg)' : ''"/></button>
      <div class="seg"><button :class="{on: store.view === 'grid'}" @click="store.view = 'grid'" title="Grid"><Icon name="grid" size="sm"/></button><button :class="{on: store.view === 'list'}" @click="store.view = 'list'" title="List"><Icon name="list" size="sm"/></button></div>
      <input v-if="store.view === 'grid'" class="hide-mobile" type="range" min="120" max="300" step="10" v-model.number="store.tile" title="Tile size" style="width:90px">
    </div>
    <div v-if="loading" class="grid"><div v-for="i in 12" :key="i" class="skeleton" style="aspect-ratio:1/1"></div></div>
    <div v-else-if="!items.length" class="empty"><div><div class="ill"><Icon name="cloud" size="xl"/></div><h3>{{ emptyText || 'No files here yet' }}</h3>
      <p v-if="allowUpload">Drag files anywhere on this page, or use the Upload button.</p></div></div>
    <div v-else-if="store.view === 'grid'" :class="['grid', {selecting: selection.length}]" :style="{'--tile': store.tile + 'px'}">
      <FileTile v-for="(f, i) in items" :key="f.folder_id + ':' + f.message_id" :f="f" :selected="selected.has(f.folder_id + ':' + f.message_id)"
        draggable="true" @dragstart="dragStart($event, f)" @click="click(f, i, $event)" @toggle="toggle(f, i)" @contextmenu="menu($event, f)"/>
    </div>
    <div v-else class="list">
      <div class="list-head"><div :class="['cb', {on: selection.length && selection.length === items.length}]" @click="selectAll"><Icon v-if="selection.length === items.length && items.length" name="check" size="sm"/></div>
        <span role="button" @click="setSort('name')">Name</span><span class="hide-sm">{{ showFolder ? 'Folder' : 'Type' }}</span><span role="button" @click="setSort('size')">Size</span><span role="button" class="hide-sm" @click="setSort('date')">Uploaded</span><span></span></div>
      <div v-for="(f, i) in items" :key="f.folder_id + ':' + f.message_id" :class="['list-row', {selected: selected.has(f.folder_id + ':' + f.message_id)}]"
        draggable="true" @dragstart="dragStart($event, f)" @click="click(f, i, $event)" @contextmenu="menu($event, f)">
        <div :class="['cb', {on: selected.has(f.folder_id + ':' + f.message_id)}]" @click.stop="toggle(f, i)"><Icon v-if="selected.has(f.folder_id + ':' + f.message_id)" name="check" size="sm"/></div>
        <div class="nm"><Thumb :file="f" mini/><span class="truncate">{{ f.name }}</span><Icon v-if="f.favorite" name="star" size="sm" style="color:#f5b301;fill:#f5b301"/><Icon v-if="f.encrypted" :name="f.unlocked ? 'unlock' : 'lock'" size="sm" class="muted"/></div>
        <span class="muted small truncate hide-sm">{{ showFolder ? folderName(f.folder_id) : (f.mime_type || f.kind) }}</span>
        <span class="muted small">{{ fmtBytes(f.size) }}</span><span class="muted small hide-sm">{{ fmtDate(f.date) }}</span>
        <button class="icon-btn" @click.stop="menu($event, f)"><Icon name="more"/></button></div>
    </div>
    <div v-if="!source.endpoint && items.length < total" class="row mt-16" style="justify-content:center"><button class="btn" @click="more">Load more ({{ (total - items.length).toLocaleString() }} remaining)</button></div>
  </div>`,
};
function key(f) { return f.folder_id + ":" + f.message_id; }

// =================================================================== viewer
const Viewer = {
  components: { Icon, FileIcon },
  data: () => ({ zoom: false, text: null, archive: null, error: null, resumeAt: 0 }),
  computed: {
    v() { return store.viewer; }, f() { return this.v.file; },
    idx() { return this.v.list.findIndex((x) => key(x) === key(this.f)); },
    src() { return fileUrl(this.f); },
    mode() {
      const m = (this.f.mime_type || "").toLowerCase(), k = this.f.kind;
      if (m.includes("heic") || m.includes("heif") || m.includes("tiff")) return "display";
      if (k === "image") return "image"; if (k === "video") return "video"; if (k === "audio") return "audio"; if (k === "pdf") return "pdf";
      if (k === "text" || /\.(txt|md|json|csv|log|ya?ml|xml|ini|conf|py|js|ts|rs|go|java|c|cpp|h|sh|toml|sql|css|html)$/i.test(this.f.name)) return this.f.size < 2e6 ? "text" : "none";
      if (k === "archive") return "archive"; return "none";
    },
  },
  watch: { f: { immediate: true, handler() { this.zoom = false; this.text = null; this.archive = null; this.error = null; this.prepare(); } } },
  created() { this.onKey = (e) => { if (store.dialog) return; if (e.key === "Escape") this.close(); else if (e.key === "ArrowRight") this.step(1); else if (e.key === "ArrowLeft") this.step(-1); }; window.addEventListener("keydown", this.onKey); },
  unmounted() { window.removeEventListener("keydown", this.onKey); this.savePos(); },
  methods: {
    close() { this.savePos(); store.viewer = null; },
    step(d) { const n = this.v.list[this.idx + d]; if (n) { this.savePos(); if (n.encrypted && !n.unlocked) return; this.v.file = n; } },
    async prepare() {
      try {
        if (this.mode === "text") this.text = await (await api(this.src, { raw: true })).text();
        if (this.mode === "archive") this.archive = await api(`/api/files/${this.f.folder_id}/${this.f.message_id}/archive`);
        if (this.mode === "video" || this.mode === "audio") { const p = await api(`/api/playback/${this.f.folder_id}/${this.f.message_id}`); this.resumeAt = p && !p.completed ? p.position : 0; }
      } catch (e) { this.error = e.message; }
    },
    media() { return this.$refs.media; },
    loaded() { const m = this.media(); if (m && this.resumeAt > 5) m.currentTime = this.resumeAt; },
    savePos() {
      const m = this.media(); if (!m || !m.currentTime) return;
      api(`/api/playback/${this.f.folder_id}/${this.f.message_id}`, { method: "PUT", body: { position: m.currentTime, duration: m.duration || null } }).catch(() => {});
    },
    tick() { const now = Date.now(); if (!this._last || now - this._last > 10000) { this._last = now; this.savePos(); } },
    entryUrl(p) { return `/api/files/${this.f.folder_id}/${this.f.message_id}/archive/entry?path=${encodeURIComponent(p)}`; },
    menu(e) { fileMenu(e, this.f, [this.f], this.v.list); },
  },
  setup() { return { actions, fmtBytes, fmtDate, folderName }; },
  template: `<div class="viewer" @mousedown.self="close">
    <div class="viewer-head"><button class="icon-btn" @click="close"><Icon name="x"/></button>
      <div class="grow"><div class="truncate" style="font-weight:650">{{ f.name }}</div><div class="small" style="color:#9aa3b5">{{ fmtBytes(f.size) }} · {{ folderName(f.folder_id) }} · {{ fmtDate(f.date) }}</div></div>
      <span class="small" style="color:#9aa3b5" v-if="v.list.length > 1">{{ idx + 1 }} / {{ v.list.length }}</span>
      <button class="icon-btn" @click="actions.download([f])" title="Download"><Icon name="download"/></button>
      <button v-if="!f.encrypted" class="icon-btn" @click="actions.share(f)" title="Share"><Icon name="link"/></button>
      <button class="icon-btn" @click="menu" title="More"><Icon name="more"/></button></div>
    <div class="viewer-body" @mousedown.self="close">
      <div v-if="error" class="viewer-card"><Icon name="alert" size="xl"/><p>{{ error }}</p></div>
      <img v-else-if="mode === 'image'" :src="src" :class="{zoomed: zoom}" @click="zoom = !zoom" alt="">
      <img v-else-if="mode === 'display'" :src="'/api/files/' + f.folder_id + '/' + f.message_id + '/display'" alt="">
      <video v-else-if="mode === 'video'" ref="media" :src="src" controls autoplay playsinline @loadedmetadata="loaded" @timeupdate="tick" @pause="savePos"></video>
      <div v-else-if="mode === 'audio'" class="audio-card"><FileIcon kind="audio"/><h3 style="margin:14px 0 2px">{{ f.title || f.name }}</h3><div class="small" style="color:#9aa3b5">{{ f.performer }}</div>
        <audio ref="media" :src="src" controls autoplay @loadedmetadata="loaded" @timeupdate="tick" @pause="savePos"></audio></div>
      <iframe v-else-if="mode === 'pdf'" :src="src" title="PDF"></iframe>
      <pre v-else-if="mode === 'text'">{{ text ?? 'Loading…' }}</pre>
      <div v-else-if="mode === 'archive'" class="archive-list">
        <div v-if="!archive" class="row" style="padding:20px"><span class="spinner"></span>Reading archive…</div>
        <div v-for="e in archive || []" :key="e.path" class="row"><Icon :name="e.is_dir ? 'folder' : 'file'" size="sm"/><span class="grow truncate">{{ e.path }}</span>
          <span class="small" style="color:#9aa3b5">{{ e.is_dir ? '' : fmtBytes(e.size) }}</span><a v-if="!e.is_dir" class="btn sm" :href="entryUrl(e.path)">Extract</a></div></div>
      <div v-else class="viewer-card"><FileIcon :kind="f.kind"/><h3>No preview available</h3><p style="color:#9aa3b5">{{ f.mime_type }}</p><button class="btn primary" @click="actions.download([f])"><Icon name="download"/>Download</button></div>
      <button v-if="idx > 0" class="viewer-nav prev" @click="step(-1)"><Icon name="chevron-left"/></button>
      <button v-if="idx < v.list.length - 1" class="viewer-nav next" @click="step(1)"><Icon name="chevron-right"/></button>
    </div></div>`,
};

// =================================================================== transfers drawer
const TransfersDrawer = {
  components: { Icon },
  computed: {
    jobs() { return Object.values(store.transfers).sort((a, b) => (TERM.has(a.status) - TERM.has(b.status)) || (b.created_at - a.created_at)); },
    local() { return uploads.items.filter((u) => ["queued", "sending", "error"].includes(u.state)); },
  },
  methods: {
    async act(j, a) {
      let body = {};
      if (a === "resume" && j.status === "waiting_for_unlock" && (j.options?.protection || "").includes("passphrase")) {
        const passphrase = await promptDialog("File passphrase", { label: `Passphrase for ${j.name}`, inputType: "password", ok: "Resume" });
        if (!passphrase) return; body = { passphrase };
      } else if (a === "resume" && j.status === "waiting_for_unlock" && !store.vault.unlocked) { ask({ type: "vault" }); return; }
      api(`/api/transfers/${j.id}/${a}`, { method: "POST", body }).catch(fail);
    },
    bulk(action) { api("/api/transfers-bulk", { method: "POST", body: { action } }).then(() => refreshTransfers()).catch(fail); },
    label(j) { return { running: j.direction === "upload" ? "Uploading" : "Downloading", pending: "Queued", receiving: "Receiving from browser", paused: "Paused", cooldown: "Retrying soon", waiting_for_network: "Waiting for Telegram", waiting_for_unlock: "Waiting for vault", completed: "Done", failed: "Failed", cancelled: "Cancelled" }[j.status] || j.status; },
    cancelLocal: cancelUpload,
  },
  setup() { return { fmtBytes, ago, store }; },
  template: `<div class="drawer"><div class="drawer-head"><h2>Transfers</h2>
      <button class="btn sm ghost" @click="bulk('pause')">Pause all</button><button class="btn sm ghost" @click="bulk('resume')">Resume</button><button class="btn sm ghost" @click="bulk('clear')">Clear done</button>
      <button class="icon-btn" @click="store.showTransfers = false"><Icon name="x"/></button></div>
    <div class="drawer-body">
      <div v-for="u in local" :key="u.key" class="transfer"><div class="row"><Icon name="upload" size="sm"/><b class="grow truncate">{{ u.name }}</b>
        <button class="icon-btn" @click="cancelLocal(u)" title="Cancel"><Icon name="x" size="sm"/></button></div>
        <div class="tbar"><span :style="{width: (u.size ? 100 * u.sent / u.size : 0) + '%'}"></span></div>
        <div class="small muted">{{ u.state === 'error' ? u.error : 'Sending to server · ' + fmtBytes(u.sent) + ' of ' + fmtBytes(u.size) }}</div></div>
      <div v-if="!jobs.length && !local.length" class="empty"><div><div class="ill"><Icon name="layers" size="xl"/></div><h3>No transfers</h3><p>Uploads and server downloads appear here.</p></div></div>
      <div v-for="j in jobs" :key="j.id" :class="['transfer', j.status]">
        <div class="row"><Icon :name="j.direction === 'upload' ? 'upload' : 'download'" size="sm"/><b class="grow truncate" :title="j.name">{{ j.name }}</b>
          <button v-if="['running','pending','cooldown','waiting_for_network'].includes(j.status)" class="icon-btn" title="Pause" @click="act(j, 'pause')"><Icon name="pause" size="sm"/></button>
          <button v-if="['paused','failed','cooldown','waiting_for_network','waiting_for_unlock','cancelled'].includes(j.status) && j.kind !== 'browser_upload' || (j.kind === 'browser_upload' && ['paused','failed'].includes(j.status))" class="icon-btn" title="Retry" @click="act(j, 'resume')"><Icon name="rotate" size="sm"/></button>
          <button v-if="!['completed','cancelled','failed'].includes(j.status)" class="icon-btn" title="Cancel" @click="act(j, 'cancel')"><Icon name="x" size="sm"/></button></div>
        <div class="tbar"><span :style="{width: (j.status === 'completed' ? 100 : j.progress || 0) + '%'}"></span></div>
        <div class="row small muted"><span>{{ label(j) }}</span><span v-if="j.total_bytes">· {{ fmtBytes(j.transferred_bytes) }} / {{ fmtBytes(j.total_bytes) }}</span><span class="spacer"></span><span>{{ ago(j.updated_at) }}</span></div>
        <div v-if="j.error && j.status !== 'completed'" class="small" style="color:var(--danger);margin-top:4px">{{ j.error }}</div>
      </div></div></div>`,
};
const TERM = new Set(["completed", "failed", "cancelled"]);

// =================================================================== views
const DriveView = {
  components: { FileBrowser, Icon, Thumb },
  computed: {
    r() { return store.route; },
    folder() { return store.folders.find((f) => f.id === this.r.id); },
    source() {
      const r = this.r;
      if (r.name === "search") return { params: { search: r.query.q, folder_id: r.query.folder } };
      if (r.name === "recent") return { endpoint: "/api/recent" };
      if (r.name === "favorites") return { params: { favorites: true } };
      if (r.name === "media") return { params: { kind: "video" } };
      if (r.name === "all") return { params: {} };
      return { params: { folder_id: r.id ?? 0 } };
    },
  },
  data: () => ({ shelf: [] }),
  watch: { "r.name": { immediate: true, handler(n) { if (n === "media") api("/api/continue").then((d) => (this.shelf = d)).catch(() => {}); } } },
  methods: { open(f) { actions.open(f, this.shelf); } },
  setup() { return { store, fmtDuration }; },
  template: `<div>
    <div v-if="r.name === 'folder' && folder && !folder.scan_complete && folder.scanning" class="callout" style="margin-bottom:14px"><span class="spinner"></span><span>Indexing this folder from Telegram — files appear as they are found.</span></div>
    <template v-if="r.name === 'media' && shelf.length"><div class="section-title"><Icon name="play" size="sm"/>Continue watching</div>
      <div class="shelf"><div v-for="f in shelf" :key="f.folder_id + ':' + f.message_id" class="tile" @click="open(f)"><div class="thumb"><Thumb :file="f"/>
        <span class="progress-line" :style="{width: Math.min(100, 100 * f.position / (f.play_duration || f.duration || 1)) + '%'}"></span></div>
        <div class="meta"><div class="name truncate">{{ f.name }}</div><div class="sub">{{ fmtDuration(f.position) }} of {{ fmtDuration(f.play_duration || f.duration) }}</div></div></div></div>
      <div class="section-title"><Icon name="film" size="sm"/>All videos</div></template>
    <FileBrowser :source="source" :show-folder="r.name !== 'folder'" :allow-upload="r.name === 'folder'"
      :empty-text="r.name === 'search' ? 'No matching files' : r.name === 'favorites' ? 'No favorites yet' : r.name === 'recent' ? 'Nothing opened recently' : undefined"/></div>`,
};

// =================================================================== shell
const Sidebar = {
  components: { Icon },
  data: () => ({ dropTarget: null }),
  computed: {
    r() { return store.route; },
    saved() { return store.folders.find((f) => f.id === 0); },
    ungrouped() { return store.folders.filter((f) => f.id !== 0 && !f.group_id && !f.hidden); },
    hidden() { return store.folders.filter((f) => f.hidden); },
    totals() { return store.folders.reduce((a, f) => ({ files: a.files + f.file_count, bytes: a.bytes + f.size_bytes }), { files: 0, bytes: 0 }); },
    activeTransfers() { return Object.values(store.transfers).filter((j) => !TERM.has(j.status)).length + uploads.items.filter((u) => u.state === "sending" || u.state === "queued").length; },
  },
  methods: {
    groupFolders(g) { return store.folders.filter((f) => f.group_id === g.id && !f.hidden); },
    active(name, id) { return this.r.name === name && (id === undefined || this.r.id === id); },
    async newFolder() {
      const name = await promptDialog("New folder", { label: "Name", placeholder: "Photos", ok: "Create" });
      if (!name) return;
      try { const f = await api("/api/folders", { method: "POST", body: { name } }); await loadFolders(); go(`/folder/${f.id}`); toast("Folder created on Telegram", "success"); } catch (e) { fail(e); }
    },
    folderMenu(e, f) {
      const groups = store.groups.map((g) => ({ icon: "layers", label: `Move to group “${g.name}”`, action: () => this.patch(f, { group_id: g.id }) }));
      openMenu(e, [
        f.id !== 0 && { icon: "edit", label: "Rename", action: () => this.rename(f) },
        { icon: "refresh", label: "Re-index from Telegram", action: () => api(`/api/folders/${f.id}/rescan`, { method: "POST" }).then(() => toast("Re-indexing…")).catch(fail) },
        f.id !== 0 && { icon: "link", label: "Invite link", action: () => api(`/api/folders/${f.id}/invite`).then((d) => { copyText(d.link); toast("Invite link copied", "success"); }).catch(fail) },
        f.id !== 0 && { icon: "globe", label: f.username ? "Make private" : "Make public", action: () => api(`/api/folders/${f.id}/public`, { method: "POST", body: { public: !f.username } }).then(() => toast("Updated", "success")).catch(fail) },
        "-", ...groups,
        f.group_id && { icon: "x", label: "Remove from group", action: () => this.patch(f, { clear_group: true }) },
        { icon: "layers", label: "New group…", action: () => this.newGroup(f) },
        f.id !== 0 && { icon: f.hidden ? "eye" : "eye-off", label: f.hidden ? "Show in sidebar" : "Hide from sidebar", action: () => this.patch(f, { hidden: !f.hidden }) },
        "-",
        f.id !== 0 && { icon: "x", label: "Remove from Drive (keep channel)", action: () => this.remove(f, true) },
        f.id !== 0 && { icon: "trash", label: "Delete folder", danger: true, action: () => this.remove(f, false) },
      ]);
    },
    async rename(f) { const name = await promptDialog("Rename folder", { value: f.name, label: "Name" }); if (name && name !== f.name) this.patch(f, { name }); },
    async patch(f, body) { try { await api(`/api/folders/${f.id}`, { method: "PATCH", body }); await loadFolders(); } catch (e) { fail(e); } },
    async newGroup(f) { const name = await promptDialog("New group", { label: "Group name", ok: "Create" }); if (!name) return;
      try { const g = await api("/api/groups", { method: "POST", body: { name } }); if (f) await this.patch(f, { group_id: g.id }); else await loadFolders(); } catch (e) { fail(e); } },
    groupMenu(e, g) { openMenu(e, [
      { icon: "edit", label: "Rename group", action: async () => { const n = await promptDialog("Rename group", { value: g.name }); if (n) api(`/api/groups/${g.id}`, { method: "PATCH", body: { name: n } }).then(loadFolders).catch(fail); } },
      { icon: "trash", label: "Delete group (keeps folders)", danger: true, action: () => api(`/api/groups/${g.id}`, { method: "DELETE" }).then(loadFolders).catch(fail) }]); },
    toggleGroup(g) { api(`/api/groups/${g.id}`, { method: "PATCH", body: { collapsed: !g.collapsed } }).then(loadFolders).catch(fail); },
    async remove(f, keep) {
      const ok = await confirmDialog(keep ? `Remove “${f.name}” from Drive?` : `Delete “${f.name}”?`,
        keep ? "The Telegram channel and its files stay intact; it just stops appearing here." : "This deletes the Telegram channel and every file in it. This cannot be undone.", { danger: !keep, ok: keep ? "Remove" : "Delete folder" });
      if (!ok) return;
      try { await api(`/api/folders/${f.id}?keep_channel=${keep}`, { method: "DELETE" }); await loadFolders(); if (this.r.id === f.id) go("/folder/0"); } catch (e) { fail(e); }
    },
    over(e, f) { if (e.dataTransfer.types.includes("application/x-tgd-files")) { e.preventDefault(); this.dropTarget = f.id; } },
    async drop(e, f) {
      this.dropTarget = null; const raw = e.dataTransfer.getData("application/x-tgd-files"); if (!raw) return; e.preventDefault();
      const items = JSON.parse(raw).filter((i) => i.folder_id !== f.id); if (!items.length) return;
      try { await api("/api/files/action", { method: "POST", body: { action: "move", items, target_folder_id: f.id } }); toast(`Moved ${items.length} file(s) to ${f.name}`, "success"); store.filesVersion++; loadFolders(); } catch (err) { fail(err); }
    },
  },
  setup() { return { store, fmtBytes, go }; },
  template: `<aside :class="['sidebar', {open: store.sidebarOpen}]">
    <div class="brand"><div class="brand-mark"><Icon name="send"/></div>Telegram Drive</div>
    <div class="sidebar-scroll">
      <button class="btn primary block upload-cta" @click="$emit('upload', $event)"><Icon name="upload"/>Upload</button>
      <div :class="['nav-item', {active: active('folder', 0), drop: dropTarget === 0}]" @click="go('/folder/0')" @contextmenu="saved && folderMenu($event, saved)" @dragover="saved && over($event, saved)" @dragleave="dropTarget = null" @drop="saved && drop($event, saved)">
        <Icon name="home"/>Saved Messages<span class="count">{{ saved?.file_count ?? '' }}</span></div>
      <div :class="['nav-item', {active: active('all')}]" @click="go('/all')"><Icon name="layers"/>All files</div>
      <div :class="['nav-item', {active: active('recent')}]" @click="go('/recent')"><Icon name="clock"/>Recent</div>
      <div :class="['nav-item', {active: active('favorites')}]" @click="go('/favorites')"><Icon name="star"/>Favorites</div>
      <div :class="['nav-item', {active: active('media')}]" @click="go('/media')"><Icon name="play"/>Videos</div>
      <div :class="['nav-item', {active: active('shares')}]" @click="go('/shares')"><Icon name="link"/>Shared links</div>
      <div :class="['nav-item', {active: active('trash')}]" @click="go('/trash')"><Icon name="trash"/>Trash</div>
      <div class="nav-section"><div class="nav-title">Folders<span class="row" style="gap:2px"><button class="icon-btn" style="width:24px;height:24px" title="Refresh folders" @click="api('/api/folders/refresh', {method:'POST'}).then(loadFolders).catch(fail)"><Icon name="refresh" size="sm"/></button><button class="icon-btn" style="width:24px;height:24px" title="New folder" @click="newFolder"><Icon name="plus" size="sm"/></button></span></div>
        <div v-for="f in ungrouped" :key="f.id" :class="['nav-item', {active: active('folder', f.id), drop: dropTarget === f.id}]" @click="go('/folder/' + f.id)" @contextmenu="folderMenu($event, f)"
          @dragover="over($event, f)" @dragleave="dropTarget = null" @drop="drop($event, f)">
          <span v-if="f.scanning" class="spinner" style="width:14px;height:14px"></span><Icon v-else name="folder"/><span class="truncate">{{ f.name }}</span>
          <span class="count">{{ f.file_count }}</span><button class="icon-btn more" style="width:24px;height:24px" @click.stop="folderMenu($event, f)"><Icon name="more" size="sm"/></button></div>
        <template v-for="g in store.groups" :key="'g' + g.id">
          <div class="group-head" @click="toggleGroup(g)" @contextmenu.prevent="groupMenu($event, g)"><span class="folder-dot" :style="{background: g.color}"></span><span class="grow truncate">{{ g.name }}</span><Icon name="chevron-down" size="sm" :style="g.collapsed ? 'transform:rotate(-90deg)' : ''"/></div>
          <template v-if="!g.collapsed"><div v-for="f in groupFolders(g)" :key="f.id" :class="['nav-item', {active: active('folder', f.id), drop: dropTarget === f.id}]" @click="go('/folder/' + f.id)" @contextmenu="folderMenu($event, f)" @dragover="over($event, f)" @dragleave="dropTarget = null" @drop="drop($event, f)">
            <Icon name="folder"/><span class="truncate">{{ f.name }}</span><span class="count">{{ f.file_count }}</span><button class="icon-btn more" style="width:24px;height:24px" @click.stop="folderMenu($event, f)"><Icon name="more" size="sm"/></button></div></template>
        </template>
        <div v-if="hidden.length" class="nav-item muted" @click="hidden.forEach(f => f._show = !f._show)"><Icon name="eye-off"/>{{ hidden.length }} hidden</div>
        <div v-for="f in hidden.filter(f => f._show)" :key="'h' + f.id" class="nav-item" @click="go('/folder/' + f.id)" @contextmenu="folderMenu($event, f)"><Icon name="folder"/><span class="truncate muted">{{ f.name }}</span></div>
      </div>
      <div class="nav-section"><div class="nav-title">Server</div>
        <div :class="['nav-item', {active: active('sync')}]" @click="go('/sync')"><Icon name="sync"/>Folder Sync</div>
        <div :class="['nav-item', {active: store.showTransfers}]" @click="store.showTransfers = !store.showTransfers"><Icon name="layers"/>Transfers<span v-if="activeTransfers" class="badge blue" style="margin-left:auto">{{ activeTransfers }}</span></div>
        <div :class="['nav-item', {active: active('storage')}]" @click="go('/storage')"><Icon name="chart"/>Storage</div>
        <div :class="['nav-item', {active: active('settings')}]" @click="go('/settings')"><Icon name="settings"/>Settings</div>
      </div>
    </div>
    <div class="sidebar-foot"><div class="row small"><b>{{ fmtBytes(totals.bytes) }}</b><span class="muted">in {{ totals.files.toLocaleString() }} files</span></div>
      <div class="usage-bar"><span :style="{width: Math.min(100, 4 + Math.log10(1 + totals.bytes / 1e6) * 15) + '%'}"></span></div>
      <div class="small muted">Stored on Telegram · no quota</div></div>
  </aside>`,
  emits: ["upload"],
  created() { this.api = api; this.loadFolders = loadFolders; this.fail = fail; },
};

const Shell = {
  components: { Sidebar, DriveView, Icon, Viewer, TransfersDrawer, SyncPage, StoragePage, SettingsPage, SharesPage, TrashPage },
  data: () => ({ q: "", dragDepth: 0 }),
  computed: {
    r() { return store.route; },
    title() {
      const r = this.r;
      return { folder: folderName(r.id ?? 0), all: "All files", recent: "Recent", favorites: "Favorites", media: "Videos", shares: "Shared links", trash: "Trash",
        sync: "Folder Sync", storage: "Storage", settings: "Settings", search: `Search: “${r.query.q || ""}”` }[r.name] || "Telegram Drive";
    },
    page() { return { sync: "SyncPage", storage: "StoragePage", settings: "SettingsPage", shares: "SharesPage", trash: "TrashPage" }[this.r.name] || "DriveView"; },
    currentFolder() { return this.r.name === "folder" ? (this.r.id ?? 0) : 0; },
    tg() { return store.telegram || {}; },
  },
  watch: { "r.name"() { if (this.r.name !== "search") this.q = ""; } },
  created() {
    this.dragEnter = (e) => { if (!e.dataTransfer?.types.includes("Files")) return; this.dragDepth++; store.dragging = true; };
    this.dragLeave = () => { if (--this.dragDepth <= 0) { this.dragDepth = 0; store.dragging = false; } };
    this.dragOver = (e) => { if (e.dataTransfer?.types.includes("Files")) e.preventDefault(); };
    this.dropFiles = (e) => { if (!e.dataTransfer?.files?.length) return; e.preventDefault(); this.dragDepth = 0; store.dragging = false; this.startUpload([...e.dataTransfer.files]); };
    window.addEventListener("dragenter", this.dragEnter); window.addEventListener("dragleave", this.dragLeave);
    window.addEventListener("dragover", this.dragOver); window.addEventListener("drop", this.dropFiles);
  },
  unmounted() { for (const [ev, fn] of [["dragenter", this.dragEnter], ["dragleave", this.dragLeave], ["dragover", this.dragOver], ["drop", this.dropFiles]]) window.removeEventListener(ev, fn); },
  methods: {
    search() { if (this.q.trim()) go(`/search?q=${encodeURIComponent(this.q.trim())}`); },
    uploadMenu(e) {
      const fid = this.currentFolder, folder = folderName(fid);
      openMenu(e, [
        { icon: "upload", label: "Files…", action: () => this.$refs.files.click() },
        { icon: "folder", label: "Folder contents…", action: () => this.$refs.folder.click() },
        "-",
        { icon: "globe", label: "From URL…", action: () => ask({ type: "url", folderId: fid, folder }) },
        { icon: "server", label: "From server disk…", action: () => ask({ type: "server", folderId: fid, folder }) },
        "-",
        { icon: "folder-plus", label: "New folder…", action: () => this.$refs.sidebar.newFolder() },
      ]);
    },
    picked(e) { const files = [...e.target.files]; e.target.value = ""; if (files.length) this.startUpload(files); },
    async startUpload(files) {
      const fid = this.currentFolder;
      let options = { protection: store.prefs.default_protection || "standard", video_mode: store.prefs.video_mode || "media" };
      if (options.protection === "vault" && !store.vault.unlocked) options.protection = "standard";
      if (files.length && (store.vault.exists || files.length > 0)) {
        const o = await ask({ type: "upload-options", count: files.length, folder: folderName(fid) });
        if (!o) return; options = o;
      }
      for (const f of files) queueUpload(f, fid, options);
      store.showTransfers = true;
    },
    themeToggle() { store.theme = { system: "dark", dark: "light", light: "system" }[store.theme]; },
    async vaultClick() {
      if (!store.vault.exists) return go("/settings?tab=encryption");
      if (store.vault.unlocked) { store.vault = await api("/api/vault/lock", { method: "POST" }); toast("Vault locked"); }
      else ask({ type: "vault" });
    },
    async signOut() { await api("/api/session/logout", { method: "POST" }); location.reload(); },
  },
  setup() { return { store, go }; },
  template: `<div class="shell">
    <Sidebar ref="sidebar" @upload="uploadMenu"/>
    <div class="main"><header class="topbar">
      <button class="icon-btn only-mobile" @click="store.sidebarOpen = !store.sidebarOpen"><Icon name="menu"/></button>
      <h1 class="truncate" style="max-width:30vw">{{ title }}</h1>
      <span class="spacer"></span>
      <form class="search" @submit.prevent="search"><Icon name="search"/><input class="input" v-model="q" placeholder="Search all files" type="search"></form>
      <button :class="['status-pill', {warn: tg.status !== 'ready'}]" @click="go('/settings?tab=telegram')" :title="tg.status === 'ready' ? 'Connected to Telegram' : 'Telegram: ' + tg.status"><span class="dot"></span><span class="lbl">{{ tg.status === 'ready' ? 'Online' : tg.status === 'offline' ? 'Offline' : 'Connecting' }}</span></button>
      <button class="icon-btn" :title="store.vault.unlocked ? 'Vault unlocked — click to lock' : 'Vault locked'" @click="vaultClick"><Icon :name="store.vault.unlocked ? 'unlock' : 'lock'"/></button>
      <button class="icon-btn" @click="themeToggle" :title="'Theme: ' + store.theme"><Icon :name="store.theme === 'dark' ? 'moon' : 'sun'"/></button>
      <button class="icon-btn" @click="signOut" title="Sign out of this browser"><Icon name="logout"/></button>
    </header>
    <main class="content">
      <div v-if="tg.status === 'offline'" class="callout warn" style="margin-bottom:14px"><Icon name="wifi"/><span class="grow">Telegram is unreachable{{ tg.error ? ': ' + tg.error : '' }}. Browsing uses the local index; uploads wait until the connection returns.</span><a href="#/settings?tab=network">Proxy settings</a></div>
      <component :is="page"/></main></div>
    <input ref="files" type="file" multiple hidden @change="picked"><input ref="folder" type="file" webkitdirectory hidden @change="picked">
    <TransfersDrawer v-if="store.showTransfers"/>
    <Viewer v-if="store.viewer"/>
    <div v-if="store.dragging" class="dropzone"><div><Icon name="upload" size="lg"/>Drop to upload to {{ title }}</div></div>
  </div>`,
};

// =================================================================== root
const Root = {
  components: { Shell, AuthScreen, TelegramSetup, DialogHost, ContextMenu, Icon },
  computed: {
    s() { return store.session; },
    screen() {
      if (!this.s) return "loading";
      if (!this.s.configured) return "setup";
      if (!this.s.authenticated) return "login";
      const st = store.telegram?.status;
      if (["no_credentials", "phone_required", "code_required", "password_required", "qr"].includes(st)) return "telegram";
      if (store.onboarding && st !== "ready") return "telegram";
      return "app";
    },
  },
  watch: { screen: { handler(v) { if (v === "app" || v === "telegram") this.boot(); }, immediate: false } },
  async created() { await this.loadSession(); },
  methods: {
    async loadSession() {
      try { store.session = await api("/api/session"); if (store.session.authenticated) { store.telegram = await api("/api/telegram/status"); this.boot(); } }
      catch (e) { store.session = { configured: true, authenticated: false }; }
    },
    async boot() {
      if (this.booted) return; this.booted = true;
      connectEvents();
      try {
        const [vault, settings] = await Promise.all([api("/api/vault"), api("/api/settings")]);
        store.vault = vault; store.prefs = settings.prefs;
        await Promise.all([loadFolders(), refreshTransfers()]);
      } catch (e) { /* not ready yet */ }
    },
    onAuthed() { this.booted = false; this.loadSession(); },
  },
  setup() { return { store }; },
  template: `<div v-if="screen === 'loading'" class="auth-wrap"><span class="spinner"></span></div>
    <AuthScreen v-else-if="screen === 'setup' || screen === 'login'" :mode="screen" @done="onAuthed"/>
    <TelegramSetup v-else-if="screen === 'telegram'"/>
    <Shell v-else/>
    <DialogHost/><ContextMenu/>
    <div class="toasts"><div v-for="t in store.toasts" :key="t.id" :class="['toast', t.level]"><Icon :name="t.level === 'error' ? 'alert' : t.level === 'success' ? 'check' : 'info'" size="sm"/>{{ t.message }}</div></div>`,
};

const app = createApp(Root);
app.component("Icon", Icon);
app.mount("#app");
