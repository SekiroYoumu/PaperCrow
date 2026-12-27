// PaperCrow runs only inside Zotero. The local engine has no browser or HTTP endpoint.
var PC,
  timer,
  listener,
  sectionID,
  runtime,
  stopping = false,
  visiting = false;
const join = PathUtils.join.bind(PathUtils);
const root = join(PathUtils.profileDir, "papercrow");
const path = (...s) => join(root, ...s);
const file = (location) => Zotero.File.pathToFile(location);
const html = "http://www.w3.org/1999/xhtml";
const intro = "我在 Zotero 里选中了这篇文章。请用 PaperCrow 把第一页打开给我看看。";
const view = {
  panel: {},
  grants: {},
  visits: {},
  settings: { parser: "embedded", openurl: "", max_chars: 12000, timeout: 60 },
};
const paneID = "papercrow-preferences";
const dismissedPref = "extensions.zotero.papercrow.welcomeDismissed";
const iconPref = "extensions.zotero.papercrow.icon";
function brandIcon(tiny = false) {
  return (
    "crow-" +
    (Services.prefs.getStringPref(iconPref, "paper") === "roost" ? "roost" : "paper") +
    (tiny ? "-16" : "") +
    ".svg"
  );
}
const defaultTarget = { base_url: "https://api.deepseek.com", model: "deepseek-flash" };
function sameTarget(a = defaultTarget, b = defaultTarget) {
  return a.base_url === b.base_url && a.model === b.model && !!a.custom === !!b.custom;
}
function destination(t = view.settings.target || defaultTarget) {
  return t.custom ? t.model + "（" + t.base_url + "）" : "DeepSeek Flash（api.deepseek.com）";
}
const chars = (limit = view.settings.max_chars) => (limit ?? 12000).toLocaleString("en-US");
function install() {}
function uninstall() {}
function report(e) {
  Zotero.logError(e);
  if (PC)
    PC.error = e.message?.startsWith("本机组件更新失败")
      ? e.message
      : "本机服务未完成操作（" + (e.name || "Error") + "），请重试。";
}
async function write(name, obj) {
  const target = path(...name.split("/"));
  const tmpPath = target + "." + Zotero.Utilities.randomString(10) + ".tmp";
  for (let attempt = 0; ; attempt++) {
    try {
      await IOUtils.writeJSON(target, obj, { tmpPath });
      return;
    } catch (e) {
      await IOUtils.remove(tmpPath, { ignoreAbsent: true }).catch(() => {});
      if (
        attempt >= 6 ||
        !["NotAllowedError", "NoModificationAllowedError", "UnknownError"].includes(e.name)
      )
        throw e;
      await Zotero.Promise.delay(25 * (attempt + 1));
    }
  }
}
// An MCP client can keep app/python.exe and its DLLs mapped long after
// Zotero closes. Never rename app or write a file that is already correct.
function relativeFile(dir, name) {
  const parts = name.split("/");
  if (parts.some((v) => !v || v === "." || v === ".." || /[\\:]/.test(v)))
    throw Error("Invalid package path");
  return join(dir, ...parts);
}
function archive(source) {
  const zip = Components.classes["@mozilla.org/libjar/zip-reader;1"].createInstance(
    Components.interfaces.nsIZipReader,
  );
  zip.open(source);
  return zip;
}
async function changedFiles(app, files, fresh) {
  const entries = Object.entries(files);
  if (fresh) return entries;
  const changed = [];
  for (let i = 0; i < entries.length; i += 16) {
    await Promise.all(
      entries.slice(i, i + 16).map(async ([name, digest]) => {
        const dest = relativeFile(app, name);
        if (!(await IOUtils.exists(dest)) || (await IOUtils.computeHexDigest(dest, "sha256")) !== digest)
          changed.push([name, digest]);
      }),
    );
  }
  return changed;
}
async function stageFiles(zip, prefix, files, staging) {
  const dirs = new Set();
  for (const [name, digest] of files) {
    const target = relativeFile(staging, name),
      dir = PathUtils.parent(target);
    if (!dirs.has(dir)) {
      await IOUtils.makeDirectory(dir, { createAncestors: true, ignoreExisting: true });
      dirs.add(dir);
    }
    zip.extract(prefix + name, file(target));
    if ((await IOUtils.computeHexDigest(target, "sha256")) !== digest)
      throw Error("Package checksum mismatch");
  }
}
async function deploy(source, temp) {
  const app = path("app"),
    staging = join(temp, "payload");
  const fresh = !(await IOUtils.exists(app));
  const zip = archive(source);
  let changed;
  try {
    const manifest = join(temp, "files.json");
    zip.extract("files.json", file(manifest));
    const files = await IOUtils.readJSON(manifest);
    const engine = await changedFiles(app, files.engine, fresh);
    const code = await changedFiles(app, files.code, fresh);
    if (engine.length) {
      const engineZip = file(join(temp, "engine.zip"));
      zip.extract("engine.zip", engineZip);
      const runtimeZip = archive(engineZip);
      try {
        await stageFiles(runtimeZip, "", engine, staging);
      } finally {
        runtimeZip.close();
      }
    }
    await stageFiles(zip, "app/", code, staging);
    changed = [...engine, ...code];
  } finally {
    zip.close();
  }
  // All bytes have been verified. Keep the old version marker until commit.
  const undo = [];
  const replace = async (src, dest) =>
    IOUtils.write(dest, await IOUtils.read(src), {
      tmpPath: join(temp, "replace.tmp"),
    });
  try {
    if (fresh) await IOUtils.move(staging, app);
    else
      for (const [name] of changed) {
        const dest = relativeFile(app, name);
        const backup = (await IOUtils.exists(dest)) ? join(temp, "old-" + undo.length) : null;
        if (backup) await IOUtils.copy(dest, backup);
        else
          await IOUtils.makeDirectory(PathUtils.parent(dest), {
            createAncestors: true,
            ignoreExisting: true,
          });
        await replace(relativeFile(staging, name), dest);
        undo.push({ dest, backup });
      }
    await IOUtils.writeUTF8(path("installed"), PC.version, { tmpPath: join(temp, "version.tmp") });
  } catch (e) {
    for (const { dest, backup } of undo.reverse()) {
      if (backup) await replace(backup, dest);
      else await IOUtils.remove(dest, { ignoreAbsent: true });
    }
    throw e;
  }
}
function prepare() {
  if (!PC.preparing)
    PC.preparing = expandRuntime().finally(() => {
      PC.preparing = null;
    });
  return PC.preparing;
}
async function expandRuntime() {
  if (!Zotero.isWin) throw Error("此试用版需要 64 位 Windows");
  if (
    !PC.refresh &&
    (await IOUtils.exists(path("installed"))) &&
    (await IOUtils.readUTF8(path("installed"))) === PC.version &&
    (await IOUtils.exists(path("app", "pythonw.exe"))) &&
    (await IOUtils.exists(path("app", "python.exe"))) &&
    (await IOUtils.exists(path("app", "papercrow", "home.py")))
  )
    return;
  const source = Services.io
    .newURI(PC.uri)
    .QueryInterface(Components.interfaces.nsIJARURI)
    .JARFile.QueryInterface(Components.interfaces.nsIFileURL).file;
  const temp = path("update-" + Zotero.Utilities.randomString(12));
  await IOUtils.makeDirectory(temp, { ignoreExisting: false });
  try {
    await deploy(source, temp);
    PC.refresh = false;
  } catch (e) {
    Zotero.logError(e);
    throw new Error("本机组件更新失败（" + e.name + "）。请检查磁盘空间和文件占用，再重试。");
  } finally {
    await IOUtils.remove(temp, { recursive: true, ignoreAbsent: true }).catch((e) => Zotero.logError(e));
  }
}
function selected() {
  const list = Zotero.getMainWindow()?.ZoteroPane?.getSelectedItems() || [];
  const item = list.length === 1 ? list[0] : null;
  if (!item || item.libraryID !== Zotero.Libraries.userLibraryID || item.deleted || item.isNote())
    return {};
  const parent = item.parentItem || item;
  if (!parent.isRegularItem() && !parent.isPDFAttachment()) return {};
  return { parent: parent.key, attachment: item.isPDFAttachment() ? item.key : "" };
}
function onShelf(item) {
  return (
    item &&
    item.libraryID === Zotero.Libraries.userLibraryID &&
    !item.deleted &&
    !item.parentItemID &&
    (item.isRegularItem() || item.isPDFAttachment())
  );
}
async function shelfItems() {
  const library = Zotero.Libraries.userLibraryID;
  await Zotero.Libraries.get(library).waitForDataLoad("item");
  return (await Zotero.Items.getAll(library, true, false)).filter(onShelf);
}
async function sameLibrary() {
  // Older releases only recorded the data directory in their heartbeat.
  // Check it before the first new heartbeat can overwrite that binding.
  const origin = path("shelf-origin.json");
  const binding = (await IOUtils.exists(origin)) ? origin : path("context.json");
  if (!(await IOUtils.exists(binding))) return true;
  const saved = await IOUtils.readJSON(binding);
  return saved.data === Zotero.DataDirectory.dir && saved.library === Zotero.Libraries.userLibraryID;
}

// The boundary is the first personal-library snapshot, not the time we happen
// to visit a row. Include trash and children so a restore or reparenting
// cannot turn an old PDF into a new, automatically delegated paper.
async function startCatalog() {
  if (PC.scan || PC.scanning) return;
  PC.scanning = true;
  try {
    const library = Zotero.Libraries.userLibraryID;
    const data = Zotero.DataDirectory.dir;
    const origin = path("shelf-origin.json");
    const saved = (await IOUtils.exists(origin)) && (await IOUtils.readJSON(origin).catch(() => null));
    if (
      saved?.data === data &&
      saved.library === library &&
      Array.isArray(saved.keys) &&
      saved.keys.every((key) => /^[A-Z0-9]{8}$/.test(key))
    ) {
      PC.origin = new Set(saved.keys);
    } else {
      const ids = await Zotero.Items.getAll(library, false, true, true);
      // Some Zotero versions return item objects even when IDs are requested.
      // A missing mapping must never grant permission to send an old paper.
      const keys = ids.map((id) => {
        const row = typeof id === "object" ? id : Zotero.Items.getLibraryAndKeyFromID(id);
        if (row?.libraryID !== library || !row.key) throw Error("个人库已变动，正在重新核对。");
        return row.key;
      });
      if (stopping) return;
      await write("shelf-origin.json", { data, library, keys });
      PC.origin = new Set(keys);
    }
    const members = new Set((await shelfItems()).map((item) => item.key));
    await IOUtils.makeDirectory(path("catalog"), { ignoreExisting: true });
    const disk = new Set();
    for (const f of await IOUtils.getChildren(path("catalog"))) {
      const m = PathUtils.filename(f).match(/^([A-Z0-9]{8})\.json$/);
      if (m) disk.add(m[1]);
    }
    if (stopping) return;
    // Each atomically published entry is its own checkpoint. Resume missing
    // entries first, then reconcile edits and deletions made while offline.
    const pending = new Set();
    const done = new Set();
    for (const key of members) (disk.has(key) ? done : pending).add(key);
    for (const key of disk) (members.has(key) ? pending : PC.queue).add(key);
    PC.scan = { members, done, pending, groups: new Map() };
    saveProgress();
  } catch (e) {
    Zotero.logError(e);
    PC.retryScan = Date.now() + 5000;
  } finally {
    PC.scanning = false;
  }
}
function saveProgress() {
  const s = PC.scan;
  if (!s || stopping || s.saving) return;
  const complete = !s.pending.size && !PC.queue.size && !PC.publishing?.size;
  const progress = { total: s.members.size, done: s.done.size, complete };
  const stamp = JSON.stringify(progress);
  if (stamp === s.saved) return;
  s.saving = true;
  write("scan.json", progress)
    .then(() => {
      s.saved = stamp;
      s.saving = false;
      saveProgress();
    })
    .catch((e) => {
      s.saving = false;
      Zotero.logError(e);
    });
}
async function pdfInventory(item) {
  const files = [];
  for (const id of item.isRegularItem() ? item.getAttachments() : [item.id]) {
    const a = Zotero.Items.get(id);
    if (!a || a.deleted || !a.isPDFAttachment()) continue;
    let filename = "PDF",
      local = "",
      stamp = 0,
      timeout;
    try {
      filename = a.attachmentFilename || filename;
      const candidate = a.getFilePath();
      if (candidate) {
        const s = await Promise.race([
          IOUtils.stat(candidate),
          new Promise((resolve) => (timeout = setTimeout(resolve, 3000))),
        ]);
        if (s?.type === "regular") {
          local = candidate;
          stamp = [s.size, s.lastModified];
        }
      }
    } catch {
      // Keep the attachment even when the local file is missing.
    } finally {
      clearTimeout(timeout);
    }
    files.push({
      key: a.key,
      title: a.getField("title") || "",
      filename,
      path: local,
      stamp,
    });
  }
  return files;
}
function cohort(item, files) {
  return !PC.origin || PC.origin.has(item.key) || files.some((f) => PC.origin.has(f.key))
    ? "existing"
    : "incoming";
}
// Setup preview. Count locally present files without reading bytes, writing
// catalog entries, selecting items, or starting the service.
async function census(all = false) {
  const result = { total: 0, readable: 0, files: 0, localKeys: {} };
  const items = await shelfItems();
  for (let i = 0; i < items.length; i += 6) {
    if (stopping) throw Error("纸鸦已停止。");
    await Promise.all(
      items.slice(i, i + 6).map(async (item) => {
        const files = await pdfInventory(item);
        if (!all && cohort(item, files) !== "existing") return;
        result.total++;
        const local = files.filter((f) => f.path);
        if (!local.length) return;
        result.readable++;
        result.files += local.length;
        result.localKeys[item.key] = Object.fromEntries(local.map((f) => [f.key, f.stamp]));
      }),
    );
  }
  return result;
}
function shelfAuthors(item) {
  if (!item.isRegularItem()) return [];
  const creators = item.getCreatorsJSON();
  const primary = Zotero.CreatorTypes.getPrimaryIDForType(item.itemTypeID);
  const role = primary && Zotero.CreatorTypes.getName(primary);
  const names = creators
    .filter((c) => c.creatorType === "author" || (role && c.creatorType === role))
    .map((c) => c.name || [c.firstName, c.lastName].filter(Boolean).join(" "))
    .filter(Boolean);
  if (names.length) return names;
  const byline = item.getField("firstCreator", true);
  return byline ? [byline] : [];
}
async function publish(key) {
  const item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, key);
  const target = path("catalog", key + ".json");
  const previous = await IOUtils.readJSON(target).catch(() => null);
  if (!onShelf(item)) {
    if (!stopping && !previous?.deleted && (previous || (await IOUtils.exists(target))))
      await write("catalog/" + key + ".json", { deleted: true });
    return false;
  }
  for (const id of item.isRegularItem() ? item.getAttachments() : [item.id]) PC.parents.set(id, key);
  const files = await pdfInventory(item);
  const tags = item.getTags();
  const collections = item.getCollections().map((id) => Zotero.Collections.get(id)).filter(Boolean);
  const groups = new Map();
  for (let c of collections) {
    while (c && !c.deleted && !groups.has(c.id)) {
      groups.set(c.id, c.name);
      if (PC.scan) {
        if (!PC.scan.groups.has(c.id)) PC.scan.groups.set(c.id, new Set());
        PC.scan.groups.get(c.id).add(key);
      }
      c = c.parentID && Zotero.Collections.get(c.parentID);
    }
  }
  const data = {
    title: item.getField("title", false, true) || files[0]?.filename || "",
    date: item.getField("date", false, true) || "",
    doi: item.getField("DOI") || "",
    journal: item.getField("publicationTitle") || "",
    abstract: item.getField("abstractNote") || "",
    authors: shelfAuthors(item),
    tags: tags.filter((t) => !t.type).map((t) => t.tag),
    imported: tags.filter((t) => t.type).map((t) => t.tag),
    collections: collections.filter((c) => !c.deleted).map((c) => c.key),
    folders: [...groups.values()],
    cohort: cohort(item, files),
    files,
  };
  if (!stopping && JSON.stringify(previous) !== JSON.stringify(data))
    await write("catalog/" + key + ".json", data);
  return true;
}
async function heartbeat(closed = false) {
  await write("context.json", {
    session: PC.session,
    data: Zotero.DataDirectory.dir,
    library: Zotero.Libraries.userLibraryID,
    port: Zotero.Prefs.get("httpServer.port") || 23119,
    ...selected(),
    closed,
  });
}
// PDF paths can be offline or cloud-backed. Keep their I/O out of the service
// heartbeat and limit pending work even when a filesystem call never returns.
function syncCatalog(priority) {
  const busy = (PC.publishing ??= new Set());
  if (!PC.scan && PC.retryScan && Date.now() >= PC.retryScan) startCatalog();
  if (busy.size || view.settings.paused) saveProgress();
  if (priority) PC.queue.add(priority);
  if (PC.scanning || (!PC.scan && PC.retryScan) || (PC.scan && !PC.lastSeen)) return;
  if (view.settings.paused && PC.scan) {
    // Pausing the backfill must not leave a trashed item or replaced PDF
    // available to an Agent. Defer only not-yet-published entries.
    for (const key of PC.queue) {
      if (PC.scan.members.has(key) && !PC.scan.done.has(key)) {
        PC.scan.pending.add(key);
        PC.queue.delete(key);
      }
    }
  }
  let count = 24;
  function start(key) {
    if (busy.has(key)) return;
    count--;
    PC.queue.delete(key);
    PC.scan?.pending.delete(key);
    busy.add(key);
    publish(key)
      .then((present) => {
        if (PC.scan) {
          for (const set of [PC.scan.members, PC.scan.done]) {
            if (present) set.add(key);
            else set.delete(key);
          }
        }
      })
      .catch((error) => {
        Zotero.logError(error);
        PC.scan?.pending.add(key);
        count = 0;
      })
      .finally(() => {
        busy.delete(key);
        pump();
        if (!busy.size) saveProgress();
      });
  }
  function pump() {
    if (stopping) return;
    const batches = [PC.queue];
    if (!view.settings.paused && PC.scan) batches.push(PC.scan.pending);
    for (const batch of batches) {
      for (const key of batch) {
        if (busy.size >= 7 || count <= 0) return;
        start(key);
      }
    }
  }
  if (priority && PC.queue.has(priority) && busy.size < 8) start(priority);
  pump();
  if (!busy.size) saveProgress();
}

async function begin(automatic = false) {
  if (PC.starting || stopping) return;
  PC.starting = true;
  try {
    if (!automatic) PC.restarts = 0;
    PC.error = "";
    if (!(await sameLibrary())) {
      PC.enabled = false;
      PC.error = "这份配置属于另一资料库。请切回原数据目录，或为新资料库使用独立的 Zotero 配置。";
      return;
    }
    startCatalog();
    await prepare();
    for (const dir of ["catalog", "commands", "drafts"])
      await IOUtils.makeDirectory(path(dir), { ignoreExisting: true });
    if (stopping) return;
    if (PC.retireLegacy) {
      // A pre-0.6.2 worker only understands "closed". Give it a full polling
      // interval to release the profile lock before issuing the next lease.
      await heartbeat(true);
      await Zotero.Promise.delay(1300);
      PC.retireLegacy = false;
      if (stopping) return;
    }
    PC.session = Zotero.Utilities.randomString(24);
    PC.stamp = PC.lastSeen = PC.selected = null;
    await IOUtils.remove(path("fault.json"), { ignoreAbsent: true });
    await heartbeat();
    if (stopping) return;
    PC.lastLaunch = Date.now();
    runtime = Components.classes["@mozilla.org/process/util;1"].createInstance(
      Components.interfaces.nsIProcess,
    );
    runtime.init(file(path("app", "pythonw.exe")));
    const args = ["-I", "-m", "papercrow.home", root, PC.session];
    runtime.runwAsync(args, args.length);
    if (!timer) timer = setInterval(tick, 520);
    PC.enabled = true;
    await IOUtils.writeUTF8(path("consent"), "local");
  } catch (e) {
    PC.enabled = false;
    report(e);
  } finally {
    PC.starting = false;
    render();
  }
}

// The normal heartbeat also maintains the catalog. On item changes send the
// selection promptly and briefly check just for its matching worker reply.
function selectionChanged() {
  if (stopping || !PC.enabled || PC.starting) return;
  const session = PC.session;
  const until = Date.now() + 1500;
  clearTimeout(PC.selectionTimer);
  PC.selectionTimer = setTimeout(function follow() {
    if (stopping || PC.session !== session || !PC.enabled) return;
    const current = selected();
    if (
      PC.selected === JSON.stringify(current) &&
      view.session === session &&
      view.panel?.parent === current.parent &&
      (view.panel?.attachment || "") === (current.attachment || "")
    ) return;
    if (Date.now() < until) PC.selectionTimer = setTimeout(follow, 45);
    tick(true);
  }, 15);
}
async function tick(fast = false) {
  if (stopping || visiting || PC.starting || !PC.enabled) return;
  visiting = true;
  const session = PC.session;
  try {
    const s = selected(),
      key = JSON.stringify(s);
    const changed = key !== PC.selected || Date.now() - PC.beat > 4000;
    if (changed) {
      await heartbeat();
      PC.beat = Date.now();
      PC.selected = key;
    }
    if (stopping || PC.starting || PC.session !== session) return;
    if (!fast || changed) syncCatalog(changed && s.parent);

    if (!runtime?.isRunning) {
      if (Date.now() - PC.lastLaunch < 1500) return;
      if (PC.restarts >= 2 && PC.error) return;
      const fault = await IOUtils.readJSON(path("fault.json")).catch(() => null);
      if (stopping || PC.starting || PC.session !== session) return;
      const reason = fault?.session === session ? fault.error : "";
      PC.retireLegacy = reason === "service_busy";
      if (PC.restarts < 2) {
        PC.restarts++;
        // Recheck missing or damaged runtime files once if Python could not start.
        if (!reason && !PC.lastSeen) PC.refresh = true;
        await begin(true);
        return;
      }
      PC.error = PC.retireLegacy
        ? "上次的服务仍在退出。请稍后重试。"
        : "本机服务已退出" + (reason ? "（" + reason + "）" : "") + "，请重试。";
      render();
      return;
    }

    // A slow first response may arrive after the warning. Keep polling and
    // accept only this launch's snapshots, including after a manual retry.
    if (await IOUtils.exists(path("view.json"))) {
      const stamp = (await IOUtils.stat(path("view.json"))).lastModified;
      if (stamp !== PC.stamp) {
        const fresh = await IOUtils.readJSON(path("view.json"));
        if (stopping || PC.starting || PC.session !== session) return;
        // Older workers could echo a new session while still holding the lock.
        if (fresh.session === session && fresh.pid === runtime.pid) {
          Object.assign(view, fresh);
          PC.stamp = stamp;
          PC.lastSeen = Date.now();
          if (PC.lastSeen - PC.lastLaunch >= 12000) PC.restarts = 0;
          PC.error = "";
          render();
          return;
        }
      }
    }
    if (!PC.error && Date.now() - (PC.lastSeen || PC.lastLaunch) > 30000) {
      PC.error = "本机服务响应较慢。可继续等待，或重试连接。";
      render();
    }
  } catch (e) {
    if (!stopping && !PC.starting && session === PC.session) {
      report(e);
      render();
    }
  } finally {
    visiting = false;
  }
}
async function command(action, data = {}) {
  if (!PC.enabled || PC.starting || !runtime?.isRunning) throw Error("本机服务未就绪，请从插件设置重试。");
  const session = PC.session;
  const id = Date.now() + "-" + Zotero.Utilities.randomString(8);
  const deadline = Date.now() + 20000;
  await write("commands/" + id + ".json", {
    action,
    ...data,
    session,
    expires: deadline / 1000,
  });
  while (Date.now() < deadline + 2000 && !stopping && session === PC.session) {
    const reply = view.session === session && view.receipts?.[id];
    if (reply) {
      if (!reply.ok) throw Error(reply.message);
      return reply.message;
    }
    if (!runtime?.isRunning) break;
    await Zotero.Promise.delay(120);
  }
  throw Error("尚未收到回执。请先检查连接列表或设置，再决定是否重试。");
}
async function startup({ rootURI, version, id }, reason) {
  PC = {
    uri: rootURI,
    version,
    session: Zotero.Utilities.randomString(24),
    refresh: reason !== 1,
    queue: new Set(),
    parents: new Map(),
    beat: 0,
    lastLaunch: Date.now(),
    bodies: new Map(),
  };
  await IOUtils.makeDirectory(root, { ignoreExisting: true });
  // A preferences window may already be open during an in-place update.
  PC.configured = (await IOUtils.exists(path("consent"))) && (await IOUtils.exists(path("settings.json")));
  Zotero.PaperCrowPreferences = { mount };
  await Zotero.PreferencePanes.register({
    pluginID: id,
    id: paneID,
    label: "PaperCrow",
    image: brandIcon(),
    src: "preferences.xhtml",
    stylesheets: ["theme.css?v=" + version, "preferences.css?v=" + version],
  });
  Zotero.uiReadyPromise
    .then(async () => {
      if (stopping) return;
      const w = Zotero.getMainWindow();
      onMainWindowLoad({ window: w });
      registerItemMenu(id);
      sectionID = Zotero.ItemPaneManager.registerSection({
        paneID: "papercrow",
        pluginID: id,
        header: { l10nID: "papercrow-panel", icon: rootURI + brandIcon(true) },
        sidenav: {
          l10nID: "papercrow-nav",
          icon: rootURI + "crow.svg?v=" + version,
          darkIcon: rootURI + "crow-night.svg",
        },
        onItemChange: ({ item, setEnabled }) => {
          setEnabled(!!item && item.libraryID === Zotero.Libraries.userLibraryID && !item.isNote());
          selectionChanged();
        },
        onDestroy: ({ body }) => PC.bodies.delete(body),
        onRender: ({ body, item }) => {
          PC.bodies.set(body, item?.parentItem?.key || item?.key);
          selectionChanged();
          draw(body);
        },
      });
      listener = Zotero.Notifier.registerObserver(
        { notify: catalogChanged },
        ["item", "item-tag", "collection-item", "collection", "file"],
        "PaperCrow",
      );
      // The old local-only consent predates the setup form. It does not mean setup finished.
      if (PC.configured) await begin();
      else if (!Services.prefs.getBoolPref(dismissedPref, false)) openWelcome();
    })
    .catch((error) => {
      report(error);
      render();
    });
}
function catalogChanged(event, type, ids, extra) {
  if (!PC.enabled && !PC.starting) return;
  if (type === "file" && event !== "download") return;
  const library = Zotero.Libraries.userLibraryID;
  for (const id of ids) {
    if (type === "collection") {
      for (const key of PC.scan?.groups.get(Number(id)) || []) PC.queue.add(key);
      continue;
    }
    const i = Number(String(id).split("-")[type === "collection-item" ? 1 : 0]);
    if (!i) continue;
    if (PC.parents.has(i)) PC.queue.add(PC.parents.get(i));
    const ref = Zotero.Items.getLibraryAndKeyFromID(i) || extra?.[id];
    if (ref?.libraryID !== library || !ref.key) continue;
    const item = Zotero.Items.get(i);
    if (!item || PC.scan?.members.has(ref.key)) PC.queue.add(ref.key);
    if (item && (item.isRegularItem() || item.isPDFAttachment())) {
      PC.queue.add(item.parentItem?.key || item.key);
      if (onShelf(item)) PC.scan?.members.add(item.key);
    }
  }
}
function activeAgents() {
  return (view.active || []).filter((a) => view.grants[a.uid]).sort((a, b) => b.active - a.active);
}
function agentName(session) {
  const g = view.grants[session.uid];
  return g.client + " · " + g.project;
}
function menuSelection(items) {
  if (items?.length !== 1) return null;
  const item = items[0];
  const parent = item.parentItem || item;
  if (
    item.deleted ||
    parent.deleted ||
    parent.libraryID !== Zotero.Libraries.userLibraryID ||
    !(item.isRegularItem() || item.isPDFAttachment())
  )
    return null;
  return { parent: parent.key, attachment: item.isPDFAttachment() ? item.key : "" };
}
function registerItemMenu(pluginID) {
  const menus = ["generate", "deliver"].map((action) => ({
    menuType: "menuitem",
    icon: PC.uri + brandIcon(true),
    onShowing(_event, ctx) {
      const selection = menuSelection(ctx.items);
      ctx.setVisible(!!selection);
      if (!selection) return;
      ctx.menuElem.dataset.pcAction = action;
      const active = activeAgents();
      const p = view.panel;
      let name = "生成 AI 卡片";
      if (action === "deliver") {
        name = "把这篇文献叼给活跃的 Agent" + (active.length === 1 ? " · " + agentName(active[0]) : "…");
        // Bind the visible destination, even if another agent connects before the click.
        ctx.menuElem.dataset.pcTarget = active.length === 1 ? active[0].channel : "";
      } else if (p.parent === selection.parent && p.model && p.model !== "local_excerpt") {
        name = cardPlan(p).retrySI ? "补读补充材料" : "更新 AI 卡片";
      }
      ctx.menuElem.setAttribute("label", name);
    },
    onCommand(_event, ctx) {
      const w = ctx.menuElem.ownerGlobal;
      runItemAction(w, action, menuSelection(ctx.items), ctx.menuElem.dataset.pcTarget).catch((e) =>
        w.alert(e.message),
      );
    },
  }));
  PC.menuID = Zotero.MenuManager.registerMenu({
    menuID: "papercrow-actions",
    pluginID,
    target: "main/library/item",
    menus,
  });
}
function notice(text) {
  const popup = new Zotero.ProgressWindow({ closeOnClick: true });
  popup.changeHeadline("PaperCrow · 纸鸦");
  popup.addDescription(Zotero.Utilities.htmlSpecialChars(text));
  popup.show();
  popup.startCloseTimer(4500);
}
async function runItemAction(w, action, selection, target) {
  const matches = () =>
    selection && selected().parent === selection.parent && selected().attachment === selection.attachment;
  if (!matches()) throw Error("选择已变化，请重新选择一篇个人文献或 PDF。");
  if (!PC.enabled || PC.error) return show();
  if (action === "deliver") {
    const agents = activeAgents();
    let recipient = agents.find((a) => a.channel === target);
    if (target && !recipient) throw Error("所选 Agent 已断开，未递送。");
    if (!agents.length) {
      PC.nextTab = "agents";
      show();
      if (PC.pane?.isConnected) paintPreferences("agents", "请在客户端刷新 MCP 后再递送。");
      return;
    }
    if (!recipient) {
      const answer = { value: 0 };
      const names = agents.map(
        (a) =>
          a.channel.slice(0, 5) +
          " · " +
          agentName(a) +
          " · " +
          (a.active ? "最近调用 " + new Date(a.active * 1000).toLocaleTimeString() : "已连接"),
      );
      if (
        !Services.prompt.select(
          w,
          "纸鸦 · 递送论文",
          "选择一个接收连接。同一连接的对话共享递送记录。",
          names,
          answer,
        )
      )
        return;
      recipient = agents[answer.value];
    }
    if (!matches()) throw Error("选择已变化，未递送。");
    await publish(selection.parent);
    if (!matches()) throw Error("选择已变化，未递送。");
    await heartbeat();
    const ticket = Zotero.Utilities.randomString(16);
    const receipt = await command("deliver", {
      ...selection,
      ticket,
      id: recipient.uid,
      channel: recipient.channel,
    });
    const deadline = Date.now() + 6500;
    while (!stopping && Date.now() < deadline) {
      const live = activeAgents().find((a) => a.uid === recipient.uid && a.channel === recipient.channel);
      if (!live) break;
      if (live.notified === ticket) {
        notice(receipt + " 可对它说「看看纸鸦刚叼来的论文」。");
        return;
      }
      await Zotero.Promise.delay(150);
    }
    if (!stopping) notice("尚未收到 MCP 连接回执，请确认 Agent 仍在线，并让它检查递送记录。");
    return;
  }
  const ready = () =>
    view.session === PC.session &&
    view.panel.parent === selection.parent &&
    !["running", "pending"].includes(view.panel.job);
  const end = Date.now() + 10000;
  while (!ready() && matches() && Date.now() < end && !stopping) await Zotero.Promise.delay(120);
  if (!matches() || stopping) return;
  if (!ready()) throw Error("纸鸦还在整理这篇论文，请稍后再试。");
  if (view.panel.job === "catalog" && view.panel.files.length && view.settings.reader) {
    await command("retry", { parent: selection.parent, revision: String(Date.now()) });
    while ((view.panel.job === "catalog" || !ready()) && matches() && Date.now() < end && !stopping)
      await Zotero.Promise.delay(120);
    if (!matches() || stopping) return;
  }
  const p = view.panel;
  const plan = cardPlan(p);
  if (!plan.model) {
    PC.nextTab = "reading";
    show();
    if (PC.pane?.isConnected) paintPreferences("reading", "请选择阅读模型。");
    return;
  }
  if (!plan.eligible) {
    if (p.role_conflict) throw Error("附件首页 DOI 与条目不符，请核对附件。");
    if (!p.files.length) throw Error("这篇论文还没有 PDF。");
    throw Error("附件尚未就绪，请在右侧纸鸦中检查正文和补充材料。");
  }
  const receipt = await makeCard(w, p, plan);
  if (receipt) notice(receipt + "。可在右侧纸鸦查看。");
}
function onMainWindowLoad({ window: w }) {
  const d = w.document;
  if (!PC) return;
  cardStyle(d);
  if (d.getElementById("pc-menu")) return;
  w.MozXULElement.insertFTLIfNeeded("papercrow.ftl");
  const m = d.createXULElement("menuitem");
  m.id = "pc-menu";
  m.setAttribute("label", "PaperCrow 设置…");
  m.addEventListener("command", show);
  d.getElementById("menu_ToolsPopup").append(m);
}
function onMainWindowUnload({ window: w }) {
  if (PC?.welcome?.ownerGlobal === w) PC.welcome = null;
  w.document.getElementById("pc-menu")?.remove();
  w.document.getElementById("pc-card-style")?.remove();
}
async function shutdown() {
  stopping = true;
  PC.welcome?.remove();
  PC.welcome = null;
  delete Zotero.PaperCrowPreferences;
  PC.pane = null;
  clearInterval(timer);
  clearTimeout(PC.selectionTimer);
  if (listener) Zotero.Notifier.unregisterObserver(listener);
  if (PC.menuID) Zotero.MenuManager.unregisterMenu(PC.menuID);
  if (sectionID) Zotero.ItemPaneManager.unregisterSection(sectionID);
  for (const w of Zotero.getMainWindows()) onMainWindowUnload({ window: w });
  if (PC?.enabled) await heartbeat(true);
}

function cardStyle(doc) {
  if (doc.getElementById("pc-card-style")) return;
  const link = doc.createElementNS(html, "link");
  link.id = "pc-card-style";
  link.rel = "stylesheet";
  link.href = PC.uri + "theme.css?v=" + PC.version;
  doc.documentElement.append(link);
}
function el(parent, tag, text = "", style = "", id = "") {
  const e = parent.ownerDocument.createElementNS(html, tag);
  if (id) e.id = "pc-" + id;
  if (text) e.textContent = text;
  e.style.cssText = style;
  parent.append(e);
  return e;
}
function label(p, s) {
  return el(
    p,
    "div",
    s,
    "font-size:12px;font-weight:650;letter-spacing:.4px;color:var(--pc-ink);margin:12px 0 5px;",
  );
}
function small(p, s, tone) {
  const hint = el(p, "div", s, "font-size:12px;margin:5px 0;");
  hint.className = "pc-hint";
  if (tone) hint.dataset.tone = tone;
  return hint;
}
function button(p, s, fn, id = "", accent = false) {
  const b = el(p, "button", s, "padding:4px 10px;margin:4px 6px 4px 0;", id);
  b.type = "button";
  if (accent) b.className = "pc-primary";
  b.onclick = async () => {
    b.disabled = true;
    const status = b.closest("#pc-settings")?.querySelector("#pc-status");
    if (status) delete status.dataset.tone;
    try {
      await fn();
    } catch (e) {
      if (status) {
        status.dataset.tone = "danger";
        status.textContent = e.message;
        status.scrollIntoView({ block: "nearest" });
      } else b.ownerGlobal.alert(e.message);
    } finally {
      b.disabled = false;
    }
  };
  return b;
}
function input(p, id, value = "", choices) {
  const x = el(
    p,
    choices ? "select" : "input",
    "",
    "line-height:1.7;min-width:120px;max-width:100%;padding:4px 7px;margin:3px 8px 3px 0;",
    id,
  );
  if (choices) for (const [v, name] of choices) el(x, "option", name).value = v;
  x.value = value;
  return x;
}
function check(p, id, text, on = false) {
  const l = el(p, "label", "", "display:block;margin:6px 0;cursor:pointer;");
  const b = el(l, "input", "", "margin:0 8px 0 0;vertical-align:middle;", id);
  b.type = "checkbox";
  b.checked = on;
  el(l, "span", text);
  return b;
}
function openPDF(key, page) {
  const a = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, key);
  if (!a || !a.isPDFAttachment()) return;
  return Zotero.getMainWindow().ZoteroPane.viewAttachment(a.id, null, false, {
    location: { pageIndex: (page || 1) - 1 },
  });
}
const roles = {
  main: "正文",
  supplement: "补充材料",
  candidate: "待确认",
  translation: "译文",
  duplicate: "同文副本",
  alternate: "其他版本",
};

function fold(p, title, id) {
  const d = el(
    p,
    "details",
    "",
    "border-top:1px solid var(--pc-line);margin:12px 0 0;padding:9px 0 0;",
    id,
  );
  el(d, "summary", title, "cursor:pointer;font-size:12px;font-weight:600;");
  return d;
}
function showPoints(box, row, p, expanded) {
  const local = p.model === "local_excerpt";
  const names = local
    ? { summary: "原文摘录", methods: "实验条件", supplement: "补充材料" }
    : {
        summary: "研究问题",
        findings: "主要发现",
        methods: "研究方法",
        limits: "局限与注意事项",
        supplement: "补充材料",
      };
  const summary = p.points.find((pt) => pt.kind === "summary") || p.points[0];
  const finding = p.points.find((pt) => pt.kind === "findings" && !pt.review && pt.text !== summary.text);
  const content = el(box, "div", "", "margin-top:8px;");
  const more = p.points.length > 1 || summary.refs.length > 1;
  const toggle = more && button(row, "", () => renderPoints(!expanded), "expand");
  if (toggle) toggle.className = "pc-link";

  function point(pt, refs, highlight = false) {
    const group = el(content, "div", "", highlight ? "margin-top:10px;" : "padding-bottom:4px;");
    group.dataset.point = pt.kind;
    if (local) group.className = "pc-quote";
    el(group, "div", pt.text, "font-size:1.04em;line-height:1.62;white-space:pre-line;");

    const pages = new Set();
    for (const ref of refs) {
      const f = p.files.find((f) => f.key === ref.file);
      const dest = ref.file + "/" + ref.page;
      if (pages.has(dest)) continue;
      pages.add(dest);
      const caption =
        (f?.role === "supplement" ? "补充材料 · " : "") +
        (ref.page ? "第 " + ref.page + " 页" : "打开 PDF");
      const link = button(group, caption + " ↗", () => {
        if (selected().parent === p.parent) return openPDF(ref.file, ref.page || 1);
      });
      link.className = "pc-link";
      link.style.margin = "3px 10px 0 0";
      link.title = [f?.filename, !ref.page && ref.at].filter(Boolean).join(" · ");
    }
    if (pt.review) {
      const review = el(group, "span", "条件待核", "font-size:11px;color:var(--pc-warning);");
      review.title = "这些数值未在同一句或表格同一行中核实，请对照原文。";
    }
  }
  function renderPoints(full) {
    expanded = full;
    box.dataset.expanded = String(full);
    if (toggle) {
      toggle.textContent = full ? "收起" : "展开卡片";
      toggle.setAttribute("aria-expanded", String(full));
    }
    content.replaceChildren();
    if (!full) {
      point(summary, finding?.refs.length ? [] : summary.refs.slice(0, 1));
      if (finding) point(finding, finding.refs, true);
      return;
    }
    for (const kind of ["summary", "findings", "methods", "limits", "supplement"]) {
      const points = p.points.filter((pt) => pt.kind === kind);
      if (!points.length) continue;
      label(content, names[kind]);
      for (const pt of points) point(pt, pt.refs);
    }
  }
  renderPoints(more && expanded);
}
function cardPlan(p) {
  const local = !p.model || p.model === "local_excerpt";
  const busy = ["running", "pending"].includes(p.job);
  const main = p.files.filter((f) => f.role === "main");
  const model = view.settings.reader;
  const trouble = Object.values(p.trouble || {});
  const unknown = p.files.filter((f) => ["main", "candidate"].includes(f.role));
  const ambiguous = unknown.length >= 2;
  const resolve =
    ambiguous &&
    !p.role_conflict &&
    model &&
    unknown.length <= 6 &&
    unknown.every((f) => f.available && f.stamp);
  const scope = p.files.filter(
    (f) => f.available && (["main", "supplement"].includes(f.role) || (resolve && f.role === "candidate")),
  );
  const eligible =
    resolve ||
    (model &&
      main.length === 1 &&
      main[0].available &&
      !ambiguous &&
      scope.every((f) => f.stamp && f.state === "ready"));
  const failedSI = scope.filter((f) => f.role === "supplement" && p.trouble?.[f.key] === "reader_failed");
  const retrySI = eligible && !local && !resolve && failedSI.length > 0;
  return {
    busy,
    main,
    model,
    trouble,
    unknown,
    ambiguous,
    resolve,
    scope,
    eligible,
    failedSI,
    retrySI,
    local,
  };
}
function cardConsent(target, limit) {
  return (
    "个人库正文及补充材料的脱敏选段、临时编号将发送至 " +
    destination(target) +
    "。每份最多 " +
    chars(limit) +
    " 字符、一次阅读。必要时另调用一次辨认附件，每份首页最多 800 字符，计入上限。按账户计费。"
  );
}
async function makeCard(w, p, options) {
  const { retrySI, failedSI, scope, resolve } = options;
  const { max_chars: limit, target } = view.settings;
  let approved = !!view.settings.manual_cards;
  if (!approved) {
    const remember = { value: false };
    if (
      !Services.prompt.confirmCheck(
        w,
        "纸鸦 · " + (retrySI ? "补读补充材料" : "生成 AI 卡片"),
        cardConsent(target, limit),
        "始终允许手动建卡和更新",
        remember,
      )
    )
      return;
    if (remember.value) {
      await command("authorize_cards", { confirm: true, target, max_chars: limit });
      approved = true;
    }
  }
  if (selected().parent !== p.parent) throw Error("选择已改变，请重新选择论文。");
  await publish(p.parent);
  return command("make_card", {
    target,
    preauthorized: approved,
    resolve,
    max_chars: limit,
    ...(retrySI ? { retry_si: failedSI.map((f) => f.key).sort() } : {}),
    parent: p.parent,
    confirm: true,
    scope: Object.fromEntries(scope.map((f) => [f.key, [f.role, f.stamp]])),
  });
}
function draw(body) {
  cardStyle(body.ownerDocument);
  const p = view.panel;
  const last = body.querySelector("[data-pc-card]");
  const same = !!last && last.dataset.parent === p.parent;
  const opened = new Set(same ? Array.from(last.querySelectorAll("details[open]"), (el) => el.id) : []);
  body.replaceChildren();
  const box = el(
    body,
    "div",
    "",
    "padding:13px 14px;border:1px solid var(--pc-line);border-radius:8px;margin:5px 0;user-select:text;",
  );
  box.dataset.pcCard = "true";
  box.dataset.parent = p.parent || "";
  const row = el(box, "div", "", "display:flex;align-items:center;gap:6px;flex-wrap:wrap;");
  const local = !p.model || p.model === "local_excerpt";
  el(row, "strong", !p.model ? "文献卡片" : local ? "本机摘录" : "AI 总结", "font-size:1.08em;flex:1;");
  const w = body.ownerGlobal;
  if (!PC.enabled || PC.error) {
    small(box, PC.error || "先接好书架，仅在本机查阅无需密钥。", PC.error ? "danger" : "");
    if (PC.configured) button(box, "插件设置", show, "manage");
    else button(box, "打开首次设置", openWelcome, "manage");
    return;
  }
  if (!p.parent || p.parent !== PC.bodies.get(body) || p.parent !== selected().parent) {
    small(box, "请在个人文库中选中一篇论文或它的 PDF。");
    return;
  }
  const plan = cardPlan(p);
  const { busy, main, model, trouble, unknown, ambiguous, resolve, eligible, failedSI, retrySI, scope } =
    plan;
  const actions = p.points?.length ? fold(box, "附件与操作", "files") : box;
  if (actions !== box) actions.open = opened.has("pc-files");
  const cold = p.job === "catalog";
  if (!busy && p.files.length && (cold || !ambiguous || resolve)) {
    button(
      (eligible && local) || retrySI || actions === box ? row : actions,
      cold ? "在本机阅读" : retrySI
        ? "补读补充材料"
        : eligible
          ? local
            ? "生成 AI 卡片"
            : "更新 AI 卡片"
          : p.model
            ? local
              ? "更新摘录"
              : "检查附件"
            : "重新检查",
      async () => {
        if (selected().parent !== p.parent) return;
        if (!cold && eligible) {
          return makeCard(w, p, plan);
        } else {
          await publish(p.parent);
          await command("retry", { parent: p.parent, revision: String(Date.now()) });
        }
      },
      "generate",
      eligible && local,
    );
  }
  if (busy) small(box, "正在整理这篇论文，可以先打开原文。", "progress");
  if (!p.files.length) small(box, "仅有题录，尚未添加 PDF。");
  if (
    p.card_error === "card_stale" ||
    p.files.some((f) => f.state === "evidence_changed") ||
    trouble.includes("evidence_changed")
  )
    small(box, "原文或附件已更改，请更新并重新核对出处。", "warning");
  if (!busy && !cold && ambiguous) {
    if (p.role_conflict) small(box, "有 PDF 的首页 DOI 与条目不符，请先检查附件是否放错了论文。");
    else if (p.failure === "roles_uncertain")
      small(box, "首页证据不足，尚未确定正文。可在 Zotero 中把对应附件命名为“正文”或“补充材料”。");
    else if (p.failure === "no_role_text") small(box, "首页没有足够的可读文字，请核对 PDF。");
    else if (p.failure) small(box, "这次未能辨认，未更改附件。请检查阅读模型或稍后重试。");
    else if (!model && unknown.length <= 6) small(box, "设置阅读模型后，生成卡片时会自动辨认附件。");
    else if (unknown.length > 6) small(box, "候选附件超过 6 份，请先在 Zotero 标明正文与补充材料。");
  } else if (!busy && p.trouble?.main && !main.length)
    small(box, "没有找到可用的正文。请检查正文 PDF 是否已添加。");
  if (trouble.includes("reader_failed")) {
    const reasons = Object.values(p.reader_errors || {});
    let reason = "请稍后重试。";
    if (reasons.includes("card_unconfirmed")) reason = "上次请求的结果未知，重试可能再次计费。";
    else if (reasons.includes("model_unauthorized")) reason = "请检查阅读模型的 API Key 和访问权限。";
    else if (reasons.some((v) => ["invalid_card", "invalid_terms", "unseen_evidence"].includes(v)))
      reason = "模型返回的格式或引文未通过核对。";
    else if (reasons.includes("model_rate_limited")) reason = "模型请求过于频繁，请稍后重试。";
    small(
      box,
      (!local && failedSI.length ? "正文卡片已保留，补充材料未读完。" : "本次阅读未完成。") + reason,
      "danger",
    );
  }
  if (trouble.includes("ocr_required")) small(box, "扫描件需要 OCR。现在可以先看原页。");
  if (p.failure === "mineru_failed")
    small(box, "MinerU 解析未完成。请核对密钥、网络或服务额度，原解析已保留。", "danger");
  if (
    p.job === "retry" &&
    !ambiguous &&
    p.files.every((f) => f.available) &&
    p.failure !== "mineru_failed" &&
    !p.trouble?.main &&
    !trouble.includes("reader_failed") &&
    !trouble.includes("ocr_required")
  )
    small(box, "部分附件尚未处理，请检查附件同步或解析方式后重试。");
  if (p.files.some((f) => !f.available)) small(box, "有附件未同步，请在 Zotero 中检查文件。");
  if (p.points?.length) {
    showPoints(box, row, p, same && last.dataset.expanded === "true");
    box.append(actions);
    if (!local) small(actions, p.model);
  }
  if (p.files.length) {
    for (const f of p.files) {
      const r = el(actions, "div", "", "display:flex;align-items:center;gap:6px;flex-wrap:wrap;");
      const read = p.coverage?.read?.[f.key];
      const state = !f.available
        ? "待同步"
        : p.trouble?.[f.key] === "reader_failed"
          ? "阅读未完成"
          : read
            ? "已摘录"
            : f.role === "duplicate"
              ? "不重复建卡"
              : f.state === "ready"
                ? "已解析"
                : ["translation", "alternate"].includes(f.role)
                  ? "未纳入卡片"
                  : "未解析";
      el(
        r,
        "span",
        (ambiguous && unknown.includes(f)
          ? "待辨认"
          : f.why.startsWith("唯一候选")
            ? "暂作正文"
            : roles[f.role] || "PDF") +
          (f.backend === "cloud" ? " · MinerU" : "") +
          " · " +
          state,
        "font-size:12px;flex:1;color:var(--pc-muted);",
      ).title = f.filename + " · " + f.why + (read ? " · 选段 " + read : "");
      button(r, f.available ? "第一页" : "同步附件", () => openPDF(f.key, 1)).title = f.filename;
      if (
        view.settings.parser === "mineru" &&
        !busy &&
        scope.includes(f) &&
        f.stamp &&
        f.backend !== "cloud"
      ) {
        button(
          r,
          "用 MinerU 解析",
          async () => {
            if (selected().parent !== p.parent) return;
            const approved = !!view.settings.mineru_upload;
            if (!approved && !w.confirm("将完整 PDF 上传至 MinerU 解析？将使用服务额度。\n\n" + f.filename))
              return;
            await publish(p.parent);
            await command("parse_pdf", {
              parent: p.parent,
              file: f.key,
              preauthorized: approved,
              stamp: f.stamp,
              role: f.role,
              confirm: true,
            });
          },
          "parse-" + f.key,
        );
      }
    }
  }
  if (!model && local && p.files.length) button(actions, "设置阅读模型", show, "manage");
  const notes = p.records?.length || 0,
    drafts = p.drafts?.length || 0;
  if (notes || drafts) {
    const details = fold(
      box,
      "共读记录 · " + notes + " 条" + (drafts ? " · " + drafts + " 份草稿" : ""),
      "history",
    );
    details.open = same && last.querySelector("#pc-history") ? opened.has("pc-history") : true;
    drawRecords(details, p, opened);
  }
}
function drawRecords(box, p, opened) {
  for (const r of p.records || []) {
    const entry = { owner: r.owner, batch: r.batch, number: r.number };
    const record = el(box, "details", "", "padding:6px 0;");
    record.id = "pc-record-" + r.owner + "-" + r.batch + "-" + r.number;
    record.open = opened.has(record.id);
    const head = el(record, "summary", "", "cursor:pointer;line-height:1.55;");
    const date = new Date(r.created);
    const day = date.toLocaleDateString("zh-CN", {
      year: date.getFullYear() === new Date().getFullYear() ? undefined : "numeric",
      month: "short",
      day: "numeric",
    });
    el(
      head,
      "span",
      day + (r.basis === "conversation" ? " · 留记" : ""),
      "font-size:11px;color:var(--pc-muted);margin-right:6px;",
    );
    el(head, "strong", r.question, "font-weight:600;");
    const preview = r.basis === "card" ? "沿用已有卡片" : r.text;
    el(
      head,
      "span",
      preview,
      "display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;margin-top:3px;",
    );
    record.addEventListener("toggle", () => {
      head.lastChild.hidden = record.open;
      head.lastChild.style.display = record.open ? "none" : "-webkit-box";
    });
    if (r.basis !== "card") el(record, "div", r.text, "white-space:pre-wrap;");
    else small(record, "沿用已有卡片");
    if (r.stale) small(record, "原文已变更，请重新核对", "warning");
    const linked = new Set();
    function pageLink(ref) {
      const page = button(
        record,
        (ref.role === "supplement" ? "补充材料 · " : "") +
          (ref.page ? "第 " + ref.page + " 页" : "打开 PDF") +
          " ↗",
        () => openPDF(ref.file, ref.page || 1),
      );
      page.className = "pc-link";
      linked.add(ref.file + "/" + ref.page);
    }
    for (const detail of r.detail || []) {
      if (detail.text !== r.text) el(record, "div", detail.text, "margin-top:6px;");
      if (detail.review) small(record, "条件待核", "warning");
      for (const ref of detail.refs) pageLink(ref);
    }
    for (const ref of r.refs || []) if (!linked.has(ref.file + "/" + ref.page)) pageLink(ref);
    const extra = fold(record, "更多", "");
    small(
      extra,
      (view.grants[r.owner]?.project || (r.archived ? r.archived + "（已撤销）" : "旧书架")) +
        " · " +
        r.via,
    );
    if (!r.stale && r.eids?.length && r.refs?.some((ref) => !ref.page)) {
      const excerpts = el(extra, "div", "", "white-space:pre-wrap;");
      button(extra, "查看原文摘录", async () => {
        if (excerpts.textContent) excerpts.hidden = !excerpts.hidden;
        else excerpts.textContent = await command("evidence", entry);
      });
    }
    const others = Object.values(view.grants).filter((g) => g.id !== r.owner);
    if (!r.stale && others.length) {
      const dest = input(
        extra,
        "",
        others[0].id,
        others.map((g) => [g.id, g.project + " · " + g.client]),
      );
      button(extra, "分享这一张", () => {
        if (
          box.ownerGlobal.confirm(
            "把这张短笺及证据、阅读详情复制给 " + view.grants[dest.value].project + "？",
          )
        )
          return command("share", { ...entry, target: dest.value });
      });
    }
    button(extra, "清理", () => {
      if (box.ownerGlobal.confirm("删除本项目的这张短笺？")) return command("forget", entry);
    });
  }
  for (const d of p.drafts || []) {
    label(box, "待确认的研究笔记");
    el(box, "div", d.text);
    button(box, "确认写入 Zotero", async () => {
      if (!box.ownerGlobal.confirm("将以下原话写成 Zotero 子笔记？\n\n" + d.text)) return;
      const parent = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, d.parent);
      if (!parent?.isRegularItem() || selected().parent !== parent.key) return;
      const note = new Zotero.Item("note");
      note.libraryID = parent.libraryID;
      note.parentID = parent.id;
      note.setNote("<p>" + Zotero.Utilities.htmlSpecialChars(d.text).replace(/\n/g, "<br/>") + "</p>");
      await note.saveTx();
      await IOUtils.remove(path("drafts", d.id + ".json"));
    });
    button(box, "舍弃", () => IOUtils.remove(path("drafts", d.id + ".json")));
  }
}
function render() {
  // A connection pulse or another project's activity must not collapse an open quote.
  const state = JSON.stringify([
    view.panel,
    view.settings,
    view.grants,
    PC.error,
    PC.enabled,
    view.session === PC.session,
    selected(),
  ]);
  if (state !== PC.rendered) {
    PC.rendered = state;
    for (const [body] of PC.bodies) if (body.isConnected) draw(body);
  }
  const panel = PC.pane;
  if (!panel?.isConnected || stopping) return;
  paintQueue(panel);
  if (
    (PC.error && panel.dataset.state !== "error") ||
    (!PC.error && panel.dataset.state === "error") ||
    (panel.dataset.state === "waiting" && view.session === PC.session)
  ) {
    paintPreferences();
  } else if (!panel.querySelector("#pc-page-agents")?.hidden) renderAgents();
}
function copyText(value) {
  Components.classes["@mozilla.org/widget/clipboardhelper;1"]
    .getService(Components.interfaces.nsIClipboardHelper)
    .copyString(value);
}
function promptFor(grant) {
  const access = [
    "本地查阅个人书架、原文、图表、通用卡和本项目短笺",
    grant.delegate &&
      (sameTarget(grant.target, view.settings.target) && view.settings.reader
        ? "按 reader_status 授权委托阅读（可能计费）"
        : "委托阅读已暂停"),
    grant.online && "联网查书目和暂存全文",
    grant.write && "提交笔记草稿和按明确指示归档",
  ].filter(Boolean);
  return [
    "请帮我把本机 Zotero 中的 PaperCrow 接到你正在使用的客户端。请先说明权限范围并征得我同意，再读取本机配置或写入。不要索取或显示 API Key。",
    "这个连接允许" + access.join("、") + "。同一个连接下的对话共用项目短笺。",
    "仅在当前 Windows 用户的 %APPDATA%\\Zotero\\Zotero\\Profiles\\*\\papercrow\\connections\\ 下查找 pc-" +
      grant.code +
      ".json。找不到或不唯一就停下来，请我在纸鸦中复制 MCP 配置。不要读取其他项目或凭据。",
    "这是本机 stdio MCP 服务。核对 command 是同一纸鸦目录的 app\\python.exe，args 依次为 -I、-m、papercrow.bridge、该目录和连接编号。只取这条 papercrow 配置。不要把路径和编号发到外部。",
    "优先用客户端提供的 MCP 设置工具。若使用 ACP，由宿主在 session/new 的 mcpServers 数组中传入 name 为 papercrow、原 command 和 args、env 为空数组的条目。若宿主不支持，请说明需要我在哪里配置。",
    "保留现有服务，不覆盖同名连接。刷新 MCP 后只调用 reader_status 验证，报告是否连通，仅在我提出研究任务后，按 reader_status 中的授权使用 forage、ask 和 ask_many。",
  ].join("\n");
}
function renderAgents() {
  const panel = PC.pane;
  const list = panel?.querySelector("#pc-list");
  if (!list) return;
  const status = panel.querySelector("#pc-status");
  const grants = Object.values(view.grants);
  const { max_chars: limit, target, reader } = view.settings;
  const delegate = panel.querySelector("#pc-delegate");
  delegate.disabled = !reader;
  if (!reader || delegate.dataset.target !== JSON.stringify(target)) delegate.checked = false;
  delegate.dataset.target = JSON.stringify(target);
  const terms = reader
    ? "可按研究任务选择个人库正文和补充材料，向 " +
      destination(target) +
      " 发送问题与脱敏选段。委托读每批最多 10 篇。觅食还可发送候选题名和卡片短摘。每篇委托或整次觅食最多 2 次调用，合计最多 " +
      chars(limit) +
      " 字符，按账户计费。"
    : "请先在「解析与阅读」启用阅读模型。";
  panel.querySelector("#pc-delegation").textContent = terms;
  panel.querySelector("#pc-delegation").hidden = !delegate.checked;
  delegate.parentElement.title = reader ? "" : "请先在解析与阅读中启用模型";
  const active = activeAgents();
  const state = JSON.stringify([
    grants,
    limit,
    target,
    reader,
    active.map((a) => a.channel).sort(),
    grants.map((g) => !!view.visits[g.id]),
  ]);
  if (list.dataset.state === state) return;
  list.dataset.state = state;
  list.replaceChildren();
  for (const grant of grants) {
    const line = el(list, "div", "", "padding:8px 0;");
    const row = el(line, "div", "", "display:flex;gap:8px;align-items:center;");
    el(row, "strong", grant.client + " · " + grant.project, "flex:1;");
    button(
      row,
      "撤销",
      async () => {
        if (!list.ownerGlobal.confirm("撤销 " + grant.client + " 对项目「" + grant.project + "」的访问？"))
          return;
        const receipt = await command("revoke", { id: grant.id });
        if (panel.isConnected) paintPreferences("agents", receipt);
      },
      "revoke-" + grant.id,
    );
    const manage = el(line, "div", "", "margin-top:6px;");
    manage.hidden = true;
    const manageButton = button(
      row,
      "管理",
      () => {
        manage.hidden = !manage.hidden;
        manageButton.setAttribute("aria-expanded", String(!manage.hidden));
        if (!manage.hidden) manage.scrollIntoView({ block: "nearest" });
      },
      "manage-" + grant.id,
    );
    row.insertBefore(manageButton, row.querySelector("button"));
    manageButton.setAttribute("aria-expanded", "false");
    const approved = grant.max_chars ?? 12000;
    const changed = !sameTarget(grant.target, target);
    small(
      line,
      [
        active.some((a) => a.uid === grant.id)
          ? "活跃 · 可递送"
          : view.visits[grant.id]
            ? "已连接过"
            : grant.manual
              ? "等待 Agent 连接"
              : "已写入 · 等待连接",
        "本地查阅",
        grant.delegate &&
          (!reader || changed
            ? "委托阅读暂停"
            : (grant.delegation === "once"
                ? "下次委托"
                : grant.delegation === "always"
                  ? "持续委托"
                  : "逐篇委托") +
              " · " +
              chars(Math.min(limit, approved)) +
              " 字符"),
        grant.online && "联网",
        grant.write && "写入",
      ]
        .filter(Boolean)
        .join("　"),
    );
    label(manage, "委托阅读 · ask / ask_many / forage");
    if (grant.delegate && changed)
      small(manage, "此前授权给 " + destination(grant.target || defaultTarget), "warning");
    small(manage, terms);
    if (grant.delegate && !grant.forage) small(manage, "原授权不含觅食。重新授权前，觅食仅检索本机。");
    small(manage, "一次授权用于下一次实际送读的单篇、批次或觅食。");
    for (const [mode, title] of [
      ["once", "允许下一次"],
      ["always", "始终允许"],
      ["off", "仅本地查阅"],
    ]) {
      const action = button(
        manage,
        title,
        async () => {
          status.textContent = await command("manage_reader", {
            id: grant.id,
            mode,
            forage: mode !== "off",
            confirm: true,
            target,
            max_chars: limit,
          });
        },
        "permission-" + mode + "-" + grant.id,
        mode === "always",
      );
      action.disabled = mode === "off" ? !grant.delegate : !reader;
    }
    if (grant.manual) {
      button(
        line,
        "复制连接提示词",
        () => {
          copyText(promptFor(grant));
          status.textContent = "已复制。请粘贴给同一台电脑上的 Agent。";
        },
        "prompt-" + grant.id,
        true,
      );
      const more = fold(line, "手动配置", "config-" + grant.id);
      small(more, "配置含本机路径和连接编号，仅粘贴到可信的本机客户端。");
      for (const acp of [false, true]) {
        button(more, acp ? "复制 ACP 会话参数" : "复制 MCP 配置", async () => {
          const config = await IOUtils.readJSON(path("connections", "pc-" + grant.code + ".json"));
          if (!view.grants[grant.id]) throw Error("连接已撤销。");
          const { command, args } = config.mcpServers.papercrow;
          copyText(
            JSON.stringify(
              acp ? { mcpServers: [{ name: "papercrow", command, args, env: [] }] } : config,
              null,
              2,
            ),
          );
          status.textContent = "已复制本机配置。";
        });
      }
    }
  }
  panel.querySelector("#pc-help").hidden = !grants.length;
}
async function keyStatus() {
  await prepare();
  const proc = Components.classes["@mozilla.org/process/util;1"].createInstance(
    Components.interfaces.nsIProcess,
  );
  proc.init(file(path("app", "pythonw.exe")));
  const args = ["-I", "-m", "papercrow.credentials", "probe"];
  proc.runwAsync(args, args.length);
  const deadline = Date.now() + 8000;
  while (proc.isRunning) {
    if (Date.now() > deadline) {
      proc.kill();
      throw Error("检查密钥超时，未更改密钥。请重试。");
    }
    await Zotero.Promise.delay(60);
  }
  const bits = proc.exitValue - 16;
  if (bits < 0 || bits > 3) throw Error("无法检查已保存的密钥，请确认当前 Windows 用户能访问凭据管理器。");
  return { deepseek: !!(bits & 1), mineru: !!(bits & 2) };
}
async function credentialPipe(service, payload) {
  const { Subprocess } = ChromeUtils.importESModule("resource://gre/modules/Subprocess.sys.mjs");
  await prepare();
  const proc = await Subprocess.call({
    command: path("app", "python.exe"),
    arguments: ["-I", "-m", "papercrow.credentials", service],
  }).catch(() => {
    throw Error("密钥组件未启动，请重启 Zotero 再试。");
  });
  const timeout = setTimeout(() => proc.kill(), service.endsWith("-test") ? 38000 : 8000);
  try {
    if (payload) await proc.stdin.write(payload);
    await proc.stdin.close();
    return (await proc.wait()).exitCode;
  } catch {
    throw Error("密钥组件未完成操作，请检查 Windows 凭据管理器后重试。");
  } finally {
    clearTimeout(timeout);
  }
}
async function saveKey(service, key, target) {
  if (!/^[!-~]{1,1024}$/.test(key)) throw Error("密钥格式不正确。请只粘贴密钥，去掉空格和换行。");
  const code =
    service === "compatible"
      ? await credentialPipe("compatible-save", JSON.stringify({ ...target, key }))
      : await credentialPipe(service, key);
  if (code !== 0) throw Error("密钥写入或读回失败，请检查 Windows 凭据管理器后重试。");
}
function field(p, title, id, val, choices) {
  const wrap = el(p, "div", "", "margin:8px 0;");
  const caption = el(wrap, "label", title, "font-weight:600;display:block;margin-bottom:4px;");
  caption.htmlFor = "pc-" + id;
  const control = input(wrap, id, val, choices);
  control.style.cssText +=
    ";display:block;width:100%;box-sizing:border-box;padding:7px 9px;margin:0;min-height:34px;";
  if (choices) {
    wrap.style.position = "relative";
    control.style.appearance = "none";
    el(
      wrap,
      "span",
      "▾",
      "position:absolute;bottom:7px;right:12px;color:var(--pc-muted);pointer-events:none;",
    );
  }
  return control;
}
function choice(panel, title, id, value, options) {
  const group = el(panel, "div", "", "margin:11px 0 6px;");
  el(group, "strong", title, "display:block;margin-bottom:5px;");
  const row = el(group, "div", "", "display:flex;gap:6px;");
  row.setAttribute("role", "group");
  row.setAttribute("aria-label", title);
  const state = { value };
  const optionsUI = options.map(([key, name]) => {
    const b = button(
      row,
      name,
      () => {
        state.value = key;
        paint();
        state.onchange();
      },
      id + "-" + key,
    );
    b.style.cssText += ";flex:1;margin:0;padding:4px;min-height:32px;line-height:1.4;font-size:13px;";
    return { key, name, b };
  });
  function paint() {
    for (const { key, name, b } of optionsUI) {
      const active = key === state.value;
      b.setAttribute("aria-pressed", String(active));
      b.textContent = (active ? "✓  " : "") + name;
      b.style.fontWeight = active ? "600" : "400";
    }
  }
  paint();
  return state;
}
function keyField(p, title, service) {
  const value = field(p, title + " API Key", service, "");
  value.type = "password";
  value.autocomplete = "off";
  value.spellcheck = false;
  value.placeholder = "粘贴 API Key";
  return value;
}
function serviceKey(parent, service) {
  const deepseek = service === "deepseek";
  const title = deepseek ? "DeepSeek" : "MinerU";
  const key = keyField(parent, title, service);
  const row = el(key.parentElement, "div", "", "", service + "-actions");
  row.className = "pc-key-actions";
  const link = el(row, "a", "申请密钥 ↗", "", service + "-link");
  link.href = deepseek ? "https://platform.deepseek.com/api_keys" : "https://mineru.net/apiManage/token";
  link.onclick = (event) => {
    event.preventDefault();
    Zotero.launchURL(link.href);
  };
  const feedback = small(row, "");
  feedback.setAttribute("role", "status");
  let revision = 0;
  function reset() {
    revision++;
    feedback.textContent = "";
    delete feedback.dataset.tone;
  }
  key.addEventListener("input", reset);
  key.clearTest = reset;
  const test = button(row, "测试连接", async () => {
    reset();
    const attempt = revision;
    feedback.textContent = "正在检查…";
    let code;
    try {
      const value = key.value.trim();
      code = /^[!-~]{0,1024}$/.test(value) ? await credentialPipe(service + "-test", value) : 4;
    } catch {
      code = 10;
    }
    if (attempt !== revision || !row.isConnected) return;
    feedback.textContent = {
      0: deepseek ? "已读取模型列表，未调用模型。" : "接口已响应，未试传文件或检查额度。",
      4: "请只粘贴密钥，去掉空格和换行。",
      5: "请先填写密钥。",
      6: "密钥无效或已过期，请重新申请。",
      7: "请求过多，请稍后再试。",
      8: "连接超时，请检查网络。",
    }[code] || "未能确认连接，请检查网络或稍后重试。";
    if (code !== 0) feedback.dataset.tone = "danger";
  }, service + "-test");
  test.title = deepseek ? "仅向 DeepSeek 查询模型列表。" : "只向 MinerU 查询随机任务号，不上传文件。";
  row.insertBefore(test, feedback);
  return key;
}
function show() {
  Zotero.Utilities.Internal.openPreferences(paneID);
}
function mount(panel) {
  PC.pane = panel;
  panel.ownerGlobal.addEventListener(
    "unload",
    () => {
      if (PC.pane === panel) PC.pane = null;
    },
    { once: true },
  );
  paintPreferences();
}
function settingsHeader(panel, message = "") {
  panel.replaceChildren();
  const nav = el(panel, "div", "", "", "tabs");
  const badge = el(nav, "img", "", "", "badge");
  badge.src = PC.uri + brandIcon();
  badge.alt = "PaperCrow";
  const status = el(panel, "div", message, "", "status");
  status.setAttribute("role", "status");
  return { nav, status };
}
function paintPreferences(tab = "reading", message = "") {
  const panel = PC?.pane;
  if (!panel?.isConnected || stopping) return;
  const { nav, status } = settingsHeader(panel, message);
  if (!PC.configured) {
    panel.dataset.state = PC.error ? "error" : "inactive";
    status.textContent = PC.error || "接好书架后，可以在这里调整阅读方式和 Agent 连接。";
    button(nav, "打开首次设置", openWelcome, "welcome-open");
    return;
  }
  panel.dataset.state = PC.error ? "error" : view.session !== PC.session ? "waiting" : "ready";
  if (PC.error) {
    status.dataset.tone = "danger";
    status.textContent = PC.error;
    button(
      panel,
      "重试",
      async () => {
        await begin();
        paintPreferences();
      },
      "restart",
      true,
    );
    return;
  }
  if (view.session !== PC.session) {
    status.textContent = "正在连接本机服务…";
    return;
  }
  const pages = {};
  function choose(key) {
    for (const [name, { section, control }] of Object.entries(pages)) {
      section.hidden = name !== key;
      control.setAttribute("aria-pressed", String(name === key));
    }
    if (key === "agents") renderAgents();
    if (key === "directory") loadDirectory();
  }
  for (const [key, name] of [
    ["reading", "解析与阅读"],
    ["directory", "本地目录"],
    ["agents", "Agent 连接"],
    ["advanced", "高级"],
  ]) {
    const control = button(
      nav,
      name,
      () => {
        status.textContent = "";
        choose(key);
      },
      "tab-" + key,
    );
    const section = el(panel, "div", "", "", "page-" + key);
    pages[key] = { section, control };
  }
  settingsPage(pages.reading.section, status);
  const loadDirectory = directoryPage(pages.directory.section, status);
  agentPage(pages.agents.section, status);
  advancedPage(pages.advanced.section, status);
  choose(PC.nextTab || tab);
  PC.nextTab = null;
}
// Read metadata only when the directory is open. This deliberately bypasses publish()
// so merely browsing a collection cannot enqueue work or trigger paid pre-reading.
const recordLabels = {
  none: "未处理",
  local: "本机提取",
  mineru: "MinerU",
  ai: "AI 记录",
  attention: "待检查",
  busy: "处理中",
};
async function directoryData() {
  const library = Zotero.Libraries.userLibraryID;
  await command("inventory");
  const snapshot = await IOUtils.readJSON(path("inventory.json"));
  if (snapshot.session !== PC.session || snapshot.library !== library)
    throw Error("资料库已切换，请刷新。");
  const all = await Zotero.Items.getAll(library, true, false);
  const folders = Zotero.Collections.getByLibrary(library, true);
  const parents = new Map(folders.map((c) => [c.id, c.parentID]));
  const rows = [];
  for (const item of all) {
    if (item.deleted || item.libraryID !== library || !(item.isRegularItem() || item.isPDFAttachment()))
      continue;
    const history = snapshot.papers[item.key];
    const files = [];
    const flags = new Set(history?.flags || []);
    const ids = item.isRegularItem() ? item.getAttachments() : [item.id];
    for (const id of ids) {
      const a = Zotero.Items.get(id);
      if (!a || a.deleted || !a.isPDFAttachment()) continue;
      const marks = history?.files[a.key] || [];
      for (const mark of marks) flags.add(mark);
      files.push({
        key: a.key,
        role: roles[history?.roles?.[a.key]],
        name: a.attachmentFilename || a.getField("title") || "PDF",
        flags: marks.length ? marks : ["none"],
      });
    }
    const groups = new Set();
    for (let id of item.getCollections()) {
      while (id && !groups.has(id)) {
        groups.add(id);
        id = parents.get(id);
      }
    }
    const creators = item.isRegularItem() ? item.getCreators() : [];
    const author = creators.find((c) => c.creatorTypeID === 1) || creators[0];
    const title = item.getField("title") || files[0]?.name || "无题名";
    const year = item.isRegularItem() ? item.getField("date")?.match(/\d{4}/)?.[0] || "" : "";
    const added = item.dateAdded?.slice(0, 10) || "";
    const by = author?.lastName || author?.firstName || "";
    const search = [
      title,
      year,
      ...creators.map((c) => c.lastName + " " + c.firstName),
      item.getField("DOI") || "",
      ...files.map((f) => f.name),
    ]
      .join(" ")
      .toLowerCase();
    rows.push({
      id: item.id,
      key: item.key,
      issue: history?.issue,
      groups,
      title,
      year,
      by,
      added,
      search,
      files,
      flags: flags.size ? [...flags] : ["none"],
    });
  }
  return { folders, rows, incomplete: snapshot.incomplete };
}
function paintQueue(panel) {
  const node = panel.querySelector("#pc-queue");
  if (!node) return;
  const q = view.queue || {};
  const pause = panel.querySelector("#pc-pause");
  if (pause) pause.textContent = view.settings.paused ? "继续" : "暂停";
  const line = (parts) => parts.filter(Boolean).join("　");
  const coverage = line([
    "可查题录 " + (q.indexed || 0) + (q.scan?.total != null ? " / " + q.scan.total : ""),
    "可查文字 " + (q.fulltext ?? "…"),
    "正文 AI 卡 " + (q.ai ?? "…"),
    q.failed && "建卡失败 " + q.failed,
    q.review && "待补齐 " + q.review,
  ]);
  const work = line([
    view.settings.paused && "后台已暂停",
    q.running > 1
      ? "处理中 " + q.running
      : q.mode && (q.mode === "manual" ? "正在建卡" : q.mode === "auto" ? "正在预读" : "本机处理中"),
    q.waiting && "待处理 " + q.waiting,
    (q.manual || q.automatic || q.mode === "auto" || q.mode === "manual") && "建卡可能计费",
    view.settings.existing === "cards" && (q.failed || q.review) && "解析与阅读 → 补齐 AI 卡片",
  ]);
  const text = [coverage, work].filter(Boolean).join("\n");
  const title = [
    q.title,
    q.excerpt != null && "仅本机摘录 " + q.excerpt + " 篇",
    q.manual && "手动建卡待处理 " + q.manual + " 篇",
    q.automatic && "后台待检查 " + q.automatic + " 篇，缺卡且附件明确时才可能计费",
  ]
    .filter(Boolean)
    .join("\n");
  if (node.textContent === text && node.title === title) return;
  node.textContent = text;
  node.title = title;
  PC.directoryUpdates?.get(node)?.();
}
function directoryPage(panel, status) {
  const queue = el(panel, "div", "", "display:flex;align-items:center;gap:10px;");
  const summary = small(queue, "");
  summary.id = "pc-queue";
  summary.style.whiteSpace = "pre-line";
  button(queue, "暂停", async () => {
    status.textContent = await command("pause", { paused: !view.settings.paused });
  }, "pause");
  paintQueue(panel);
  let data,
    selected = 0,
    filter = "",
    page = 0,
    loading = false;
  const expanded = new Set();
  const pageSize = 50;
  const header = el(panel, "div", "", "", "directory-summary");
  const counts = el(header, "strong", "", "", "directory-count");
  const progress = el(header, "progress");
  progress.setAttribute("aria-label", "有处理记录的文献占比");
  const refresh = button(header, "刷新", () => load(), "refresh-directory");
  const chips = el(panel, "div", "", "", "filters");
  const controls = el(panel, "div", "", "", "directory-controls");
  const search = input(controls, "search");
  search.type = "search";
  search.placeholder = "搜索标题、作者、年份、DOI 或文件名";
  search.setAttribute("aria-label", search.placeholder);
  const order = input(controls, "order", "added", [
    ["added", "最近添加"],
    ["year", "年份从新到旧"],
    ["title", "标题排序"],
  ]);
  order.setAttribute("aria-label", "文献排序");
  const grid = el(panel, "div", "", "", "directory");
  const tree = el(grid, "div", "", "", "tree");
  const right = el(grid, "div", "", "", "papers");
  const bottom = el(panel, "div", "", "", "pagination");
  counts.title = "当前范围内有本机提取、云解析或 AI 记录的文献，含子分类。一篇可有多种记录。";
  function dot(parent, flag) {
    const mark = el(parent, "i");
    mark.className = "pc-dot pc-" + flag;
    mark.title = recordLabels[flag];
    mark.setAttribute("aria-label", mark.title);
  }
  function filterRows() {
    page = 0;
    paint();
  }
  search.oninput = search.onchange = order.onchange = filterRows;
  function drawTree() {
    tree.replaceChildren();
    const sizes = new Map([[0, data.rows.length]]);
    for (const r of data.rows)
      for (const id of r.groups.size ? r.groups : [-1]) sizes.set(id, (sizes.get(id) || 0) + 1);
    function folder(id, title, depth) {
      const n = sizes.get(id) || 0;
      const b = button(
        tree,
        "",
        () => {
          selected = id;
          for (const el of tree.children) el.setAttribute("aria-pressed", String(el === b));
          filterRows();
        },
        "folder-" + id,
      );
      b.setAttribute("aria-pressed", String(id === selected));
      b.style.setProperty("padding-left", Math.min(depth, 4) * 10 + 6 + "px", "important");
      b.title = title + " · " + n;
      el(b, "div", title);
      el(b, "span", String(n));
    }
    folder(0, "我的文献库", 0);
    const depths = new Map();
    for (const c of data.folders) {
      const depth = (depths.get(c.parentID) || 0) + 1;
      depths.set(c.id, depth);
      folder(c.id, c.name, depth);
    }
    folder(-1, "未分类", 1);
  }
  function belongs(row, id) {
    return id === 0 || (id === -1 ? !row.groups.size : row.groups.has(id));
  }
  function paint() {
    if (!data) return;
    const query = search.value.toLowerCase().trim();
    const scope = data.rows.filter((r) => belongs(r, selected) && r.search.includes(query));
    const n = scope.filter((r) => r.flags.some((f) => ["local", "mineru", "ai"].includes(f))).length;
    counts.textContent = "已有记录  " + n + " / " + scope.length;
    progress.max = scope.length || 1;
    progress.value = n;
    chips.replaceChildren();
    for (const flag of ["", ...Object.keys(recordLabels)]) {
      const count = flag ? scope.filter((r) => r.flags.includes(flag)).length : scope.length;
      if (!count && flag === "busy" && filter !== flag) continue;
      const b = button(
        chips,
        "",
        () => {
          filter = flag && filter === flag ? "" : flag;
          filterRows();
        },
        "filter-" + (flag || "all"),
      );
      b.setAttribute("aria-pressed", String(filter === flag));
      if (flag) dot(b, flag);
      el(b, "b", (recordLabels[flag] || "全部") + " " + count);
    }
    const rows = scope.filter((r) => !filter || r.flags.includes(filter));
    page = Math.min(page, Math.max(0, Math.ceil(rows.length / pageSize) - 1));
    rows.sort((a, b) =>
      order.value === "title"
        ? a.title.localeCompare(b.title)
        : b[order.value].localeCompare(a[order.value]) || b.id - a.id,
    );
    right.replaceChildren();
    const head = el(right, "div");
    head.className = "pc-paper pc-head";
    for (const text of ["状态", "标题", "作者", "年份"]) el(head, "div", text);
    if (!rows.length) small(right, scope.length ? "没有符合此状态的文献。" : "暂无匹配的文献。");
    for (const r of rows.slice(page * pageSize, (page + 1) * pageSize)) {
      const line = el(right, "div");
      line.className = "pc-paper";
      const toggle = button(
        line,
        "",
        () => {
          if (expanded.has(r.key)) expanded.delete(r.key);
          else expanded.add(r.key);
          showFiles();
        },
        "expand-" + r.key,
      );
      toggle.className = "pc-expand";
      const arrow = el(toggle, "b");
      const flags = el(toggle, "div");
      for (const f of Object.keys(recordLabels)) if (r.flags.includes(f)) dot(flags, f);
      toggle.title =
        "查看 " + r.files.length + " 份附件 · " + r.flags.map((f) => recordLabels[f]).join("、");
      toggle.setAttribute("aria-label", toggle.title);
      const select = button(
        line,
        r.title,
        async () => {
          const w = Zotero.getMainWindow();
          await w.ZoteroPane.selectItem(r.id);
          w.focus();
        },
        "select-" + r.key,
      );
      select.title = r.title + "\n添加于 " + r.added;
      el(line, "div", r.by).title = r.by;
      el(line, "div", r.year);
      const children = el(right, "div");
      children.className = "pc-children";
      const issue = {
        roles: "需要辨认正文与补充材料",
        candidate: "需要重新确认自动建卡范围",
        invalid_card: "模型回复未通过卡片格式校验",
        unconfirmed: "上次请求结果未知，重试可能再次计费",
        changed: "附件版本已变化，请核对后再建卡",
        reader: "阅读未完成，可在侧栏重试",
        missing: "部分 PDF 未下载到本机",
        parser: "MinerU 解析未完成",
        other: "处理未完成，请到条目侧栏检查",
      }[r.issue];
      if (issue) {
        toggle.title += " · " + issue;
        toggle.setAttribute("aria-label", toggle.title);
      }
      function showFiles() {
        const open = expanded.has(r.key);
        toggle.setAttribute("aria-expanded", String(open));
        arrow.textContent = open ? "▾" : "▸";
        children.hidden = !open;
        if (!open || children.childElementCount) return;
        el(children, "p", r.title, "margin:0;padding:6px 12px 0;overflow-wrap:anywhere;");
        el(
          children,
          "p",
          ["添加于 " + r.added, issue].filter(Boolean).join(" · "),
          "margin:0;padding:2px 12px;color:var(--pc-muted);",
        );
        for (const f of r.files) {
          const entry = el(children, "div");
          const marks = el(entry, "div");
          for (const flag of f.flags) dot(marks, flag);
          el(marks, "span", f.flags.map((k) => recordLabels[k]).join(" · "));
          const pdf = button(entry, [f.role, f.name].filter(Boolean).join(" · "), () => openPDF(f.key));
          pdf.title = "打开 PDF · " + f.name;
          button(entry, "第一页", async () => {
            Zotero.getMainWindow().focus();
            await openPDF(f.key, 1);
          }).title = f.name;
          button(entry, "定位", async () => {
            const a = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, f.key);
            const local = a && !a.deleted && (await a.getFilePathAsync());
            if (!local || !(await IOUtils.exists(local))) throw Error("附件尚未下载到本机。");
            file(local).reveal();
          }).title = "在文件夹中显示";
        }
      }
      showFiles();
    }
    right.scrollTop = 0;
    bottom.replaceChildren();
    if (rows.length > pageSize) {
      button(
        bottom,
        "上一页",
        () => {
          page--;
          paint();
        },
        "prev",
      ).disabled = page === 0;
      el(bottom, "span", page + 1 + " / " + Math.ceil(rows.length / pageSize));
      button(
        bottom,
        "下一页",
        () => {
          page++;
          paint();
        },
        "next",
      ).disabled = (page + 1) * pageSize >= rows.length;
    }
  }
  // The queue is live, but inventory is a snapshot. Coalesce progress updates,
  // including the last one if a previous inventory request is still in flight.
  let dirty = false,
    scheduled = null,
    lastLoad = 0;
  const visible = () => !stopping && panel.isConnected && !panel.hidden;
  function schedule() {
    if (!dirty || loading || scheduled !== null || !visible()) return;
    scheduled = setTimeout(() => {
      scheduled = null;
      if (visible()) load(true);
    }, Math.max(0, lastLoad + 4000 - Date.now()));
  }
  // render() addresses the settings root, while this pane may be replaced.
  (PC.directoryUpdates ??= new WeakMap()).set(summary, () => {
    dirty = true;
    schedule();
  });
  async function load(background = false) {
    if (loading) {
      dirty = true;
      return;
    }
    if (scheduled !== null) clearTimeout(scheduled);
    scheduled = null;
    dirty = false;
    loading = refresh.disabled = true;
    if (!background) counts.textContent = "正在读取本机记录…";
    try {
      data = await directoryData();
      if (!visible()) return;
      const treeTop = tree.scrollTop;
      const paperTop = right.scrollTop;
      if (selected > 0 && !data.folders.some((c) => c.id === selected)) selected = 0;
      drawTree();
      paint();
      tree.scrollTop = treeTop;
      right.scrollTop = paperTop;
      if (!background)
        status.textContent = data.incomplete ? "部分短笺记录暂时无法读取，稍后可刷新。" : "";
    } catch (e) {
      if (!visible()) return;
      counts.textContent = "读取失败，请刷新";
      if (!background) status.textContent = e.message;
    } finally {
      loading = refresh.disabled = false;
      lastLoad = Date.now();
      schedule();
    }
  }
  return load;
}
function advancedPage(panel, status) {
  const limit = field(panel, "原文字符上限", "max-chars", view.settings.max_chars);
  const seconds = field(panel, "阅读超时（秒）", "timeout", view.settings.timeout);
  for (const [input, min, max] of [
    [limit, 2000, 60000],
    [seconds, 15, 300],
  ]) {
    input.type = "number";
    input.min = min;
    input.max = max;
    input.step = 1;
  }

  const note = small(
    panel,
    "2,000–60,000 字符，默认 12,000。建卡按每份附件计算，辨认首页也计入。Agent 委托阅读按每篇论文计算，两次调用共用上限。",
  );
  limit.parentElement.append(note);
  seconds.title = "15–300 秒，默认 60 秒";
  const school = fold(panel, "学校馆藏（可选）", "school");
  const url = field(school, "学校 OpenURL", "openurl", view.settings.openurl || "");
  button(school, "使用 Zotero 的地址", () => {
    url.value = Zotero.Prefs.get("openURL.resolver") || "";
  });
  small(school, "留空可移除地址。");
  const row = el(panel, "div", "", "margin-top:16px;");
  button(
    row,
    "保存高级设置",
    async () => {
      const max_chars = limit.valueAsNumber,
        timeout = seconds.valueAsNumber;
      if (!Number.isInteger(max_chars) || max_chars < 2000 || max_chars > 60000) {
        status.textContent = "请输入 2,000 到 60,000 之间的整数字符数。";
        limit.focus();
        return;
      }
      if (!Number.isInteger(timeout) || timeout < 15 || timeout > 300) {
        status.textContent = "请输入 15 到 300 之间的整数秒数。";
        seconds.focus();
        return;
      }
      const raiseCards = view.settings.manual_cards && max_chars > view.settings.max_chars;
      const raiseAuto = view.settings.auto && max_chars > view.settings.max_chars;
      const target = view.settings.target;
      if (
        (raiseAuto || raiseCards) &&
        !panel.ownerGlobal.confirm(
          (raiseAuto ? "后台自动预读已开启。" : "") +
            "允许今后建卡时每份正文或补充材料最多发送 " +
            chars(max_chars) +
            " 个原文字符给 " +
            destination(target) +
            "？可能按账户计费。",
        )
      )
        return;
      status.textContent = "正在保存…";
      status.textContent = await command("advanced", {
        target,
        options: { max_chars, timeout, openurl: url.value.trim() },
        confirm_auto: raiseAuto,
        confirm_cards: raiseCards,
      });
      url.value = view.settings.openurl || "";
      renderAgents();
    },
    "save-advanced",
    true,
  );
  button(
    row,
    "恢复阅读默认值",
    () => {
      limit.value = 12000;
      seconds.value = 60;
      status.textContent = "保存后生效。";
    },
    "defaults",
  );

  const appearance = fold(panel, "外观", "appearance");
  const icon = choice(appearance, "纸鸦图标", "icon", Services.prefs.getStringPref(iconPref, "paper"), [
    ["paper", "纸翼"],
    ["roost", "归鸦"],
  ]);
  icon.onchange = () => {
    Services.prefs.setStringPref(iconPref, icon.value);
    PC.pane.querySelector("#pc-badge").src = PC.uri + brandIcon();
  };
  small(appearance, "重启 Zotero 后生效。");
}
function compatibleForm(form, status, settings, resetAuto) {
  const fields = el(form, "div", "", "", "provider-fields");
  const profiles = settings.profiles || [];
  const initial = settings.target?.custom ? settings.target : profiles[0];
  let presets;
  if (profiles.length) {
    presets = field(fields, "最近使用", "profiles", "0", [
      ...profiles.map((p, i) => [String(i), destination(p)]),
      ["new", "添加其他模型…"],
    ]);
    presets.onchange = () => {
      const pick = profiles[Number(presets.value)];
      base.value = pick?.base_url || "";
      model.value = pick?.model || "";
      resetEndpoint();
      resetAuto();
      if (pick) probe();
      else base.focus();
    };
  }
  const base = field(fields, "Base URL", "base-url", initial?.base_url || "");
  base.placeholder = "https://api.example.com/v1";
  base.spellcheck = false;
  base.maxLength = 512;
  const model = field(fields, "模型 ID", "model-id", initial?.model || "");
  model.placeholder = "填写服务商提供的完整模型名";
  model.spellcheck = false;
  model.maxLength = 200;
  const key = keyField(fields, "兼容接口", "compatible");
  key.parentElement.querySelector("label").textContent = "API Key";
  const blank = "粘贴密钥，本机服务可留空";
  const saved = "此地址已有密钥 · 留空沿用，填写可替换";
  key.placeholder = blank;
  function resetEndpoint() {
    feedback.textContent = testHint;
    delete feedback.dataset.tone;
    key.value = "";
    key.placeholder = blank;
  }
  base.oninput = () => {
    resetEndpoint();
    resetAuto();
    if (presets) presets.value = "new";
  };
  model.oninput = () => {
    feedback.textContent = testHint;
    delete feedback.dataset.tone;
    resetAuto();
    if (presets) presets.value = "new";
  };
  function config(probing = false) {
    const raw = base.value.trim();
    let url;
    try {
      if (
        !/^https?:\/\/[A-Za-z0-9._:[\]-]+(\/[A-Za-z0-9._~/-]*)?$/i.test(raw) ||
        /\/\.{1,2}(\/|$)/.test(raw)
      )
        throw Error();
      url = new form.ownerGlobal.URL(raw);
      if (url.protocol !== "https:" && !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname))
        throw Error();
    } catch {
      throw Error("请填写 HTTPS 接口地址，不含密钥、查询参数或片段。仅本机可用 HTTP。");
    }
    const base_url =
      url.origin +
      url.pathname
        .replace(/\/+$/, "")
        .replace(/\/chat\/completions$/, "")
        .replace(/\/+$/, "");
    const name = probing ? "probe" : model.value.trim();
    if (!name || /[\x00-\x1f\x7f]/.test(name)) throw Error("请填写模型 ID。");
    return { base_url, model: name, custom: true };
  }
  async function probe() {
    if (form.hidden || !base.value.trim()) return;
    const raw = base.value;
    try {
      const target = config(true);
      const code = await credentialPipe("compatible-probe", JSON.stringify(target));
      if (base.value === raw) key.placeholder = code === 17 ? saved : blank;
    } catch {
      if (base.value === raw) key.placeholder = blank;
    }
  }
  base.onchange = probe;
  const row = el(form, "div", "", "display:flex;align-items:center;gap:6px;");
  const testHint = "";
  button(
    row,
    "测试连接",
    async () => {
      const target = config();
      const payload = JSON.stringify({ ...target, key: key.value.trim() });
      status.textContent = "";
      feedback.textContent = "正在测试连接…";
      const code = await credentialPipe("compatible-test", payload);
      const messages = {
        0: "接口和 JSON 回复正常。点击「保存设置」后生效。",
        4: "请检查接口地址、模型 ID 和密钥格式。",
        5: "此地址尚未保存密钥，请先填写 API Key。",
        6: "服务拒绝访问，请核对 API Key 和模型权限。",
        7: "接口限流，请检查额度或稍后重试。",
        8: "测试超过 30 秒，请稍后重试。",
        9: "模型已回复，但未按要求返回 JSON。请检查模型是否支持结构化输出。",
        10: "未得到有效回复。请检查服务是否运行、接口路径和模型 ID。",
      };
      if (feedback.textContent === "正在测试连接…")
        feedback.textContent = messages[code] || "测试未完成，请检查本机服务。";
      feedback.dataset.tone = code ? "danger" : "progress";
    },
    "test-model",
  );
  const feedback = small(row, testHint);
  feedback.id = "pc-test-result";
  feedback.setAttribute("role", "status");
  function clearFeedback() {
    feedback.textContent = testHint;
    delete feedback.dataset.tone;
  }
  key.oninput = clearFeedback;

  return { config, probe, key, clearFeedback };
}
function openWelcome() {
  if (stopping || PC.configured) return;
  const w = Zotero.getMainWindow();
  w.focus();
  if (PC.welcome?.isConnected) return;
  const dialog = el(w.document.documentElement, "dialog", "", "", "welcome");
  PC.welcome = dialog;
  dialog.setAttribute("aria-label", "PaperCrow 首次设置");
  const link = el(dialog, "link");
  link.rel = "stylesheet";
  link.href = PC.uri + "preferences.css?v=" + PC.version;
  const panel = el(dialog, "div", "", "", "settings");
  panel.dataset.state = "first";
  dialog.oncancel = (event) => {
    if (PC.setupBusy) event.preventDefault();
  };
  dialog.onclose = () => {
    dialog.remove();
    if (stopping || PC.welcome !== dialog) return;
    PC.welcome = null;
    if (!PC.configured) Services.prefs.setBoolPref(dismissedPref, true);
    if (dialog.returnValue === "agents") {
      PC.nextTab = "agents";
      show();
    }
    if (PC.pane?.isConnected) paintPreferences();
  };
  setupPage(panel);
  dialog.showModal();
}
function setupPage(panel, step = 1) {
  const { nav, status } = settingsHeader(panel);
  const heading = el(nav, "strong", ["接好书架", "选配服务", "试读一篇"][step - 1]);
  heading.tabIndex = -1;
  heading.setAttribute("autofocus", "");
  if (step > 1) heading.focus();
  el(nav, "span", step + " / 3", "margin-inline-start:auto;font-size:12px;");
  const close = button(nav, "×", () => PC.welcome.close(), "dismiss");
  close.setAttribute("aria-label", "关闭首次设置");
  const box = el(panel, "fieldset", "", "", "guide");
  function advance(next) {
    if (!panel.isConnected || stopping) return;
    setupPage(panel, next);
  }
  async function run(action) {
    if (PC.setupBusy) return;
    PC.setupBusy = close.disabled = box.disabled = true;
    try {
      await action();
    } finally {
      PC.setupBusy = close.disabled = box.disabled = false;
    }
  }
  if (step === 1) {
    small(box, "无需密钥就能搜文献、读原文、看图表。");
    const index = check(box, "index", "在本机提前索引已有和新增 PDF（推荐）", true);
    small(box, "首次整理会在后台读取 PDF，占用一些时间和磁盘空间。取消勾选后按需读取。");
    agentPage(box, status, (request) => run(async () => {
      status.textContent = "正在启动本机书架…";
      const mode = index.checked ? "index" : "demand";
      if (!PC.enabled) await begin();
      if (!PC.enabled || PC.error) throw Error(PC.error || "本机服务未就绪。");
      await command("settings", {
        options: { parser: "embedded", reader: false, existing: mode, incoming: mode },
      });
      PC.configured = true;
      if (request) {
        status.textContent = "正在连接 " + (request.agent || request.client) + "…";
        await command("pair", request);
      }
      advance(2);
    }));
    return;
  }
  if (step === 2) {
    small(box, "可单独开启，也可以稍后在「解析与阅读」中设置。密钥保存在 Windows 凭据管理器。");
    const services = [];
    let lookup;
    function savedKeys() {
      return lookup ||= keyStatus().catch((error) => {
        lookup = null;
        throw error;
      });
    }
    function option(name, title, hint) {
      const section = el(box, "div");
      const enable = check(section, "enable-" + name, title);
      small(section, hint);
      const key = serviceKey(section, name);
      key.parentElement.hidden = true;
      services.push({ name, enable, key });
      enable.onchange = async () => {
        status.textContent = "";
        key.parentElement.hidden = !enable.checked;
        save.hidden = !services.some((s) => s.enable.checked);
        skip.textContent = save.hidden ? "先用本机" : "跳过";
        if (!enable.checked) {
          key.value = "";
          key.clearTest();
          return;
        }
        try {
          if ((await savedKeys())[name]) key.placeholder = "已保存 · 留空沿用";
        } catch (e) {
          if (enable.checked) status.textContent = e.message;
        }
      };
      return enable;
    }
    const ds = option("deepseek", "DeepSeek · AI 卡片、委托阅读和觅食",
      "授权后按任务发送问题、题录、卡片或原文选段，按用量计费。");
    const miner = option("mineru", "MinerU · 扫描件、公式和复杂表格",
      "需要时再确认上传整份 PDF，消耗解析额度。提前索引仍在本机完成。");
    const actions = el(box, "div", "", "", "guide-actions");
    const skip = button(actions, "先用本机", () => advance(3), "skip-services");
    const save = button(actions, "保存并继续", () => run(async () => {
      const selected = services.filter((s) => s.enable.checked);
      for (const { name, key } of selected) {
        const value = key.value.trim();
        if (value && !/^[!-~]{1,1024}$/.test(value)) throw Error("请只粘贴密钥，去掉空格和换行。");
        if (!value && !(await savedKeys())[name])
          throw Error("请填写 " + (name === "deepseek" ? "DeepSeek" : "MinerU") + " 密钥，或取消勾选。");
      }
      status.textContent = "正在保存设置…";
      for (const { name, key } of selected) {
        if (!key.value.trim()) continue;
        await saveKey(name, key.value.trim());
        key.value = "";
        key.placeholder = "已保存 · 留空沿用";
        lookup = null;
      }
      const { existing, incoming } = view.settings;
      await command("settings", { options: {
        parser: miner.checked ? "mineru" : "embedded", reader: ds.checked,
        target: defaultTarget, existing, incoming,
      } });
      advance(3);
    }), "save-services", true);
    save.hidden = true;
    return;
  }
  const grant = Object.values(view.grants)[0];
  if (!grant) {
    el(box, "strong", "本机书架已启动");
    small(box, "在 Zotero 选中一篇带 PDF 的论文，点右侧的纸鸦图标，打开第一页。");
  } else {
    if (grant.manual) {
      small(box, "先把接入提示词发给 " + grant.client + "，完成配置后刷新 MCP。");
      button(box, "复制接入提示词", () => {
        copyText(promptFor(grant));
        status.textContent = "已复制接入提示词。";
      }, "copy-setup");
    } else small(box, "请重启 " + grant.client + " 或刷新 MCP，保持 Zotero 打开。");
    function example(text, id) {
      const line = el(box, "div", "", "display:flex;align-items:center;gap:12px;margin:14px 0;");
      el(line, "div", text, "flex:1;");
      button(line, "复制", () => {
        copyText(text);
        status.textContent = "已复制，替换成自己的题名或问题后发给 Agent。";
      }, id);
    }
    example("请用 PaperCrow 找到《论文题名》，打开 PDF 第一页给我看。", "try-read");
    example("请用 PaperCrow 觅食，帮我找找有没有人研究过……", "try-forage");
    small(box, "当前仅允许本地查阅。" + (view.settings.reader
      ? "想让模型参与觅食，可在「Agent 连接」中打开「管理」，选择「允许下一次」。"
      : "以后可以在「解析与阅读」中添加阅读模型。"));
  }
  const actions = el(box, "div", "", "", "guide-actions");
  if (!grant) button(actions, "连接 Agent", () => PC.welcome.close("agents"), "connect");
  button(actions, "完成", () => PC.welcome.close(), "finish", true);
}
function settingsPage(panel, status) {
  const settings = view.settings;
  let revision = 0;
  function edited() {
    revision++;
    status.textContent = "";
    delete status.dataset.tone;
  }
  const levels = [
    ["demand", "按需阅读"],
    ["index", "提前索引全文（推荐）"],
    ["cards", "提前生成 AI 卡片"],
  ];
  const depth = el(panel, "div", "", "display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px;");
  const existing = field(depth, "已有文献", "existing", settings.existing || "demand", levels);
  const incoming = field(depth, "以后新增", "incoming", settings.incoming || "demand", levels);
  const localHint = small(panel, "");
  // A pre-0.7.1 perpetual grant is narrower. Leave it alone unless the user
  // explicitly opts in, independently of a one-off refill of existing papers.
  const extend = settings.incoming === "cards" && !settings.inferred_incoming
    ? check(panel, "extend-incoming", "以后新增也送读唯一正文候选和本机识别的补充材料（保存时确认）")
    : null;
  if (extend) extend.onchange = edited;
  const wantsAI = () => [existing, incoming].some((field) => field.value === "cards");
  const parser = choice(panel, "PDF 解析", "parser", settings.parser, [
    ["embedded", "本机提取文字"],
    ["mineru", "MinerU 云解析"],
    ...(settings.parser === "off" ? [["off", "暂停提取"]] : []),
  ]);
  const cloud = el(panel, "div");
  small(cloud, "适合扫描件、公式和复杂表格。");
  const miner = serviceKey(cloud, "mineru");
  const upload = check(
    cloud,
    "mineru-upload",
    "始终允许将所选 PDF 全文上传至 MinerU（使用服务额度）",
    !!settings.mineru_upload,
  );
  const active = settings.reader ? (settings.target?.custom ? "compatible" : "deepseek-flash") : "local";
  const model = choice(panel, "阅读模型", "model", active, [
    ["local", "仅本机摘录"],
    ["deepseek-flash", "DeepSeek Flash"],
    ["compatible", "OpenAI 兼容"],
  ]);
  const ai = el(panel, "div");
  const ds = serviceKey(ai, "deepseek");
  const custom = el(ai, "div");
  const compat = compatibleForm(custom, status, settings, () => {
    edited();
    manual.checked = false;
    updateConsent();
  });
  const manual = check(ai, "manual-cards", "始终允许手动建卡和更新", !!settings.manual_cards);
  function resetCards() {
    for (const field of [existing, incoming]) if (field.value === "cards") field.value = "demand";
  }
  const consentHint = small(ai, "");
  function updateConsent() {
    if (fillButton) fillButton.hidden = existing.value !== "cards";
    if (extend) extend.parentElement.hidden = incoming.value !== "cards";
    const changed =
      model.value !== active ||
      (model.value === "compatible" &&
        (custom.querySelector("#pc-model-id")?.value !== settings.target?.model ||
          custom.querySelector("#pc-base-url")?.value !== settings.target?.base_url));
    localHint.textContent = wantsAI()
      ? "建卡前会核对模型和发送范围。已有文献只送读这次确认的附件版本。"
      : "提前索引只在本机提取可用 PDF 的文字。";
    consentHint.hidden = !(
      (manual.checked && (!settings.manual_cards || changed)) ||
      wantsAI()
    );
    consentHint.textContent =
      "向所选模型发送正文和补充材料的脱敏选段及临时编号，每份上限 " +
      chars(view.settings.max_chars) +
      " 字符，按账户计费。" +
      (manual.checked ? "需要辨认附件时另读首页，计入上限。" : "");
  }
  manual.onchange = updateConsent;
  existing.onchange = incoming.onchange = () => {
    edited();
    updateConsent();
  };
  for (const key of [miner, ds, compat.key]) key.addEventListener("input", edited);
  let known, loading;
  function refreshKeys() {
    if (!loading)
      loading = keyStatus()
        .then((state) => {
          known = state;
          for (const [name, field] of [
            ["deepseek", ds],
            ["mineru", miner],
          ]) {
            if (state[name]) field.placeholder = "已保存 · 留空沿用，填写可替换";
          }
        })
        .catch((e) => {
          loading = null;
          if (!cloud.hidden || !ds.parentElement.hidden) status.textContent = e.message;
        });
    return loading;
  }
  let last = active;
  function change() {
    if (model.value !== last) {
      if (model.value === "local") resetCards();
      manual.checked = false;
    }
    last = model.value;
    cloud.hidden = parser.value !== "mineru";
    if (cloud.hidden) {
      miner.value = "";
      miner.clearTest();
      upload.checked = false;
    } else refreshKeys();
    ai.hidden = last === "local";
    ds.parentElement.hidden = last !== "deepseek-flash";
    custom.hidden = last !== "compatible";
    if (ds.parentElement.hidden) {
      ds.value = "";
      ds.clearTest();
    } else refreshKeys();
    if (custom.hidden) {
      compat.key.value = "";
      compat.clearFeedback();
    } else compat.probe();
    updateConsent();
  }
  model.onchange = parser.onchange = () => {
    edited();
    change();
  };

  let fillButton;
  change();
  const row = el(panel, "div", "", "margin-top:16px;display:flex;justify-content:flex-end;align-items:center;");
  async function applySettings(refill) {
    save.disabled = true;
    if (fillButton) fillButton.disabled = true;
    try {
      // An early click can still be waiting for the first runtime extraction
      // when the user changes provider or returns to local reading.
      const attempt = revision;
      const selectedParser = parser.value;
      const reader = model.value !== "local";
      const customReader = model.value === "compatible";
      const target = customReader ? compat.config() : defaultTarget;
      const budget = view.settings.max_chars;
      const background = wantsAI();
      if (background && !reader) throw Error("提前生成 AI 卡片需要选择阅读模型。");
      if (selectedParser === "off" && [existing, incoming].some((f) => f.value !== "demand"))
        throw Error("请先选择 PDF 解析方式，再提前整理文献。");
      const manual_cards = reader && manual.checked;
      const changedTarget = !sameTarget(target, settings.target);
      const confirm = incoming.value === "cards" &&
        (settings.incoming !== "cards" || changedTarget || extend?.checked === true);
      const bulk = existing.value === "cards" && (refill || settings.existing !== "cards" || changedTarget);
      if (refill && (!bulk || confirm || incoming.value !== settings.incoming || changedTarget))
        throw Error("请先保存更改的阅读设置，再补齐卡片。");
      const inputs = [];
      if (selectedParser === "mineru") inputs.push(["mineru", miner, "MinerU"]);
      if (reader)
        inputs.push(customReader ? ["compatible", compat.key, "兼容接口"] : ["deepseek", ds, "DeepSeek"]);
      const values = inputs.map(([name, control, label]) => ({
        name,
        control,
        label,
        value: control.value.trim(),
      }));
      for (const { name, control, label, value } of values) {
        if (value) continue;
        if (name === "compatible") {
          if (
            ["127.0.0.1", "localhost", "[::1]"].includes(
              new panel.ownerGlobal.URL(target.base_url).hostname,
            )
          )
            continue;
          let result;
          try {
            result = await credentialPipe("compatible-probe", JSON.stringify(target));
          } catch (error) {
            if (attempt !== revision) return;
            throw error;
          }
          if (attempt !== revision) return;
          if (result === 17) continue;
          if (result !== 16) throw Error("无法检查此地址的密钥，请核对地址与凭据管理器。");
        } else {
          await refreshKeys();
          if (attempt !== revision || !known) return;
          if (known[name]) continue;
        }
        status.textContent = "请填写 " + label + " API Key。";
        control.focus();
        return;
      }
      // Changing a policy must not turn a paper already on the shelf into a
      // future addition. Snapshot parent and attachment keys before consent.
      let files, baseline;
      if (bulk || confirm || existing.value !== settings.existing || incoming.value !== settings.incoming) {
        const ids = await Zotero.Items.getAll(Zotero.Libraries.userLibraryID, false, true, true);
        baseline = ids.map((id) => (typeof id === "object" ? id : Zotero.Items.getLibraryAndKeyFromID(id)).key);
        if (revision !== attempt) return;
      }
      const scope = "向 " + destination(target) + " 发送脱敏选段和临时编号，每份最多 " +
        chars(budget) + " 字符。费用取决于模型和实际用量，无法准确估算。不会自动上传整份 PDF。";
      const roles = "仅有一份正文候选时，即使附件名只是 PDF，也按正文送读。包括本机识别出的补充材料。译本、副本和仍需辨认的附件跳过。";
      function cancel() {
        status.textContent = "已取消。本次修改未保存，未启动新的建卡任务。";
        status.scrollIntoView({ block: "nearest" });
      }
      if (bulk) {
        status.textContent = "正在核对本机附件与已有卡片…";
        const count = await census(true);
        files = count.localKeys;
        const estimate = JSON.parse(await command("estimate", { files }));
        if (revision !== attempt || !panel.isConnected) return;
        status.textContent = "";
        if (refill && !estimate.calls) {
          status.textContent = "当前本机附件没有需要补齐的卡片。";
          return;
        }
        if (!panel.ownerGlobal.confirm(
          (refill ? "补齐已有文献的 AI 卡片？\n\n" : "为已有文献生成 AI 卡片？\n\n") +
          "共 " + count.total + " 篇，" + count.readable + " 篇有本机 PDF，预计可跳过已有卡片 " +
          estimate.skip + " 篇。正文和补充材料分别计，预计最多调用 " + estimate.calls +
          " 次。只处理本次核对的附件版本。已成功的卡片保留，失败的会重试。\n\n" + roles + "\n\n" + scope
        )) return cancel();
      }
      if (confirm && !panel.ownerGlobal.confirm(
        "以后每次新收藏文献，都自动生成 AI 卡片？\n\n" + roles + "\n\n" + scope +
        " 每份正文或补充材料通常调用一次，持续生效，直到你更改设置。"
      )) return cancel();
      for (const { name, control, value } of values) {
        if (!value) continue;
        status.textContent = "正在保存密钥…";
        await saveKey(name, value, target);
        if (revision !== attempt) return;
        control.value = "";
        known = { ...known, [name]: true };
        control.placeholder = "已保存 · 留空沿用，填写可替换";
      }
      status.textContent = "正在保存设置…";
      const message = await command("settings", {
        options: {
          parser: selectedParser,
          mineru_upload: selectedParser === "mineru" && upload.checked,
          reader,
          target,
          manual_cards,
          existing: existing.value,
          incoming: incoming.value,
          max_chars: budget,
        },
        confirm_auto: confirm,
        confirm_existing: bulk,
        confirm_inferred: bulk || confirm,
        files,
        baseline,
      });
      if (panel.isConnected)
        paintPreferences("reading", bulk ? message + " 请在「本地目录」查看建卡进度与待处理项。" : message);
    } finally {
      save.disabled = false;
      if (fillButton) fillButton.disabled = false;
    }
  }
  if (settings.existing === "cards") {
    fillButton = button(row, "补齐 AI 卡片", () => applySettings(true), "fill-cards");
    fillButton.title = "重新核对已有文献，只补缺少或失败的卡片。确认前不会送读。";
  }
  const save = button(
    row,
    "保存设置",
    () => applySettings(false),
    "save",
    true,
  );
  save.style.cssText += ";padding:4px 18px;min-height:32px;font-size:13px;margin:0;";
}
function agentPage(panel, status, start = null) {
  if (!start) el(panel, "div", "", "", "list");
  const form = !start && Object.keys(view.grants).length
    ? fold(panel, "添加另一个连接", "add-client")
    : el(panel, "div");
  const clients = ["Codex", "Claude Desktop", "Claude Code", "VS Code"];
  const fields = start ? el(form, "div", "", "", "guide-fields") : form;
  const client = field(
    fields,
    "客户端",
    "client",
    clients.find((c) => !Object.values(view.grants).some((g) => !g.manual && g.client === c)) || "other",
    [...clients.map((c) => [c, c]), ["other", "其他 Agent（提示词 / MCP / ACP）"]],
  );
  const custom = el(form, "div");
  const agent = field(custom, "Agent 名称", "agent", "");
  agent.maxLength = 60;
  agent.placeholder = "输入名称，或从 ACP Registry 选择";
  const registry = el(custom, "div");
  const pick = button(
    registry,
    "从 ACP Registry 选择",
    async () => {
      status.textContent = "正在加载公开的 Agent 名单…";
      try {
        const r = await Zotero.HTTP.request(
          "GET",
          "https://cdn.agentclientprotocol.com/registry/v1/latest/registry.json",
          { responseType: "json", timeout: 10000 },
        );
        // Registry entries are display names only. Never run a listed installer or command.
        const names = Array.from(
          new Set(
            r.response.agents
              .slice(0, 1000)
              .map((a) => a?.name)
              .filter(
                (n) => typeof n === "string" && n.trim() && n.length <= 60 && !/[\x00-\x1f\x7f]/.test(n),
              ),
          ),
        ).sort((a, b) => a.localeCompare(b));
        if (!names.length) throw Error();
        const list = input(registry, "registry", "", [["", "选择 Agent…"], ...names.map((n) => [n, n])]);
        list.onchange = () => {
          if (list.value) agent.value = list.value;
        };
        pick.remove();
        status.textContent = "";
      } catch {
        status.textContent = "无法加载 ACP Registry，可直接填写 Agent 名称。";
      }
    },
    "load-registry",
  );

  const direct = small(form, "自动备份并写入客户端的 MCP 配置。");
  client.onchange = () => {
    custom.hidden = client.value !== "other";
    direct.hidden = !custom.hidden;
    pair.textContent = custom.hidden ? "授权并接入" : "授权并生成提示词";
  };
  const project = field(fields, "项目名称", "project", "我的项目");
  project.maxLength = 60;
  const local = check(form, "local", "允许查阅个人书架、原文、图表、通用卡和本项目短笺");
  small(form, "同一连接下的对话共用授权和项目短笺。客户端可能把查到的材料发给它的模型。");
  let delegate, online, write;
  if (!start) {
    delegate = check(form, "delegate", "始终允许 Agent 委托阅读");
    const notice = small(form, "");
    notice.hidden = true;
    delegate.onchange = () => {
      notice.hidden = !delegate.checked;
    };
    const extra = fold(form, "更多权限（可选）", "more");
    notice.id = "pc-delegation";
    online = check(extra, "online", "联网查书目和 DOI，使用学校馆藏暂存全文");
    write = check(extra, "write", "提交笔记草稿，按明确指示归档指定正文至个人库");
  }
  const actions = start ? el(form, "div", "", "", "guide-actions") : form;
  if (start) button(actions, "暂不连接", () => start(null), "start");
  const pair = button(
    actions,
    "授权并接入",
    async () => {
      const title = project.value.trim();
      if (!local.checked || !title || (client.value === "other" && !agent.value.trim())) {
        status.textContent = "请填好客户端和项目名称，并勾选本地查阅范围。";
        return;
      }
      const request = {
        client: client.value,
        agent: agent.value.trim(),
        target: view.settings.target,
        max_chars: view.settings.max_chars,
        project: title,
        local: true,
        delegate: !!delegate?.checked,
        delegation: delegate?.checked ? "always" : "off",
        forage: !!delegate?.checked,
        online: !!online?.checked,
        write: !!write?.checked,
      };
      if (start) return start(request);
      status.textContent = client.value === "other" ? "正在生成本机配置…" : "正在写入并核对客户端配置…";
      const receipt = await command("pair", request);
      if (panel.isConnected) paintPreferences("agents", receipt);
    },
    "pair",
    true,
  );
  client.onchange();
  if (start) return;
  pair.style.marginTop = "14px";
  const help = el(panel, "div", "", "margin-top:14px;border-radius:6px;padding:10px 12px;", "help");
  el(help, "div", intro);
  button(
    help,
    "复制第一句话",
    () => {
      copyText(intro);
      status.textContent = "已复制。";
    },
    "copy",
  );
}
