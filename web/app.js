"use strict";

const byId = (id) => document.getElementById(id);
const fileList = byId("file-list");
const search = byId("search");
const sort = byId("sort");
const dropZone = byId("drop-zone");
const fileInput = byId("file-input");
const transferPanel = byId("transfer-panel");
const transferList = byId("transfer-list");
const clearTransfers = byId("clear-transfers");
const filterButtons = [...document.querySelectorAll(".nav-item")];
const breadcrumb = byId("breadcrumb");
const folderUp = byId("folder-up");
const libraryTitle = byId("library-title");
const dialog = byId("operation-dialog");
const operationForm = byId("operation-form");
const operationName = byId("operation-name");
const deletePassword = byId("delete-password");
const operationCancel = byId("operation-cancel");
const operationConfirm = byId("operation-confirm");
const movePicker = byId("move-picker");
const moveFolders = byId("move-folders");
const moveStatus = byId("move-status");
const selectAll = byId("select-all");
const refreshButton = byId("refresh");
const previewDialog = byId("preview-dialog");
const previewContent = byId("preview-content");
const NOTICE_DURATION = 2500;
const noticeTimers = new WeakMap();

const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const collator = new Intl.Collator("ru", { numeric: true, sensitivity: "base" });
const date = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", year: "numeric" });
const extensions = {
  image: new Set("apng avif bmp gif heic heif ico jfif jpeg jpg png svg tif tiff webp".split(" ")),
  document: new Set("csv doc docm docx epub log md odf odp ods odt pdf ppt pptx rtf tex txt xls xlsx".split(" ")),
  archive: new Set("7z bz2 gz rar tar xz zip zst".split(" ")),
};
const previewImages = new Set("png jpg jpeg gif webp avif bmp ico svg".split(" "));
const previewText = new Set("txt md log csv tsv json xml yaml yml ini toml py js html css sh bat cmd".split(" "));
const selection = new Map();
let visibleFiles = [];
let searchTimer;
let searchTruncated = false;
let zipBusy = false;
let previewVersion = 0;
let pdfTask = null;

let files = [];
let category = "all";
let categoryTitle = "Все файлы";
let currentPath = pathFromLocation();
let fileState = "pending";
let listingError = null;
let refreshVersion = 0;
let manualRefresh = false;
let sizeRefreshVersion = 0;
let folderSizes = null;
let dragDepth = 0;
const uploadQueue = [];
let uploading = false;
let operation = null;

function pathFromLocation() {
  return new URLSearchParams(window.location.search).get("path") || "";
}

function folderUrl(path) {
  return path ? "/?" + new URLSearchParams({ path }) : "/";
}

function childPath(path, name) {
  return path ? path + "/" + name : name;
}

function parentPath(path) {
  return path.slice(0, Math.max(0, path.lastIndexOf("/")));
}

function folderName(path) {
  return path.slice(path.lastIndexOf("/") + 1) || "Хранилище";
}

function apiUrl(route, params) {
  return route + "?" + new URLSearchParams(params);
}

function jsonOptions(payload) {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) };
}

function query() {
  return search.value.trim();
}

function entryKey(file) {
  return childPath(file.path, file.name);
}

function activeEntry(file) {
  return { path: file.path, name: file.name, type: file.type };
}

function previewType(name) {
  const dot = name.lastIndexOf(".");
  const suffix = dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
  if (previewImages.has(suffix)) return "image";
  if (previewText.has(suffix)) return "text";
  return suffix === "pdf" ? "pdf" : "";
}

async function apiJson(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw new Error("Не удалось связаться с сервером.");
  }
  if (response.status === 401) {
    window.location.replace("/login");
    throw new Error("Войдите в FileDock.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || data === null) {
    const error = new Error(data?.error || "Не удалось выполнить запрос.");
    error.status = response.status;
    throw error;
  }
  return data;
}

function getListing(path) {
  return apiJson(apiUrl("/api/files", { path }));
}

function fileSize(bytes) {
  const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return number.format(bytes) + " " + units[unit];
}

function entrySize(file) {
  return file.type === "directory" ? folderSizes?.[entryKey(file)] : file.size;
}

function sizeLabel(size) {
  return size === undefined ? (folderSizes ? "Недоступно" : "…") : fileSize(size);
}

async function refreshStorageSizes() {
  const version = ++sizeRefreshVersion;
  try {
    const result = await apiJson("/api/sizes", { cache: "no-store" });
    if (version !== sizeRefreshVersion) return;
    folderSizes = Object.assign(Object.create(null), result.folders);
    byId("storage-size").textContent = fileSize(result.total);
  } catch {
    if (version !== sizeRefreshVersion || folderSizes) return;
    folderSizes = Object.create(null);
    byId("storage-size").textContent = "Недоступно";
  }
  if (sort.value === "size") {
    renderFiles();
  } else {
    for (const cell of fileList.querySelectorAll("[data-folder-size]")) {
      cell.textContent = sizeLabel(folderSizes[cell.dataset.folderSize]);
    }
  }
}

function getCategory(name) {
  const dot = name.lastIndexOf(".");
  if (dot < 1) return "other";
  const extension = name.slice(dot + 1).toLowerCase();
  for (const [kind, set] of Object.entries(extensions)) {
    if (set.has(extension)) return kind;
  }
  return "other";
}

function element(tag, className, content) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined) node.textContent = content;
  return node;
}

function icon(name) {
  const node = element("i", "icon icon-" + name);
  node.setAttribute("aria-hidden", "true");
  return node;
}

function folderLink(path, className, label) {
  const link = element("a", className, label);
  link.href = folderUrl(path);
  link.addEventListener("click", (event) => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigate(path);
  });
  return link;
}

function renderBreadcrumb(container, path, picker) {
  const parts = path ? ["Хранилище", ...path.split("/")] : ["Хранилище"];
  container.replaceChildren();
  for (const [index, name] of parts.entries()) {
    if (index > 0) {
      const divider = element("span", "crumb-divider", "/");
      divider.setAttribute("aria-hidden", "true");
      container.append(divider);
    }
    const destination = parts.slice(1, index + 1).join("/");
    let crumb;
    if (index === parts.length - 1) {
      crumb = element("strong", "crumb-name", name);
      crumb.setAttribute("aria-current", "page");
    } else if (picker) {
      crumb = element("button", "crumb-name", name);
      crumb.type = "button";
      crumb.addEventListener("click", () => loadMoveFolders(picker, destination, true));
    } else {
      crumb = folderLink(destination, "crumb-name", name);
    }
    crumb.title = name;
    crumb.dir = "auto";
    container.append(crumb);
  }
  container.scrollLeft = container.scrollWidth;
}

function renderLocation() {
  renderBreadcrumb(breadcrumb, currentPath);
  folderUp.hidden = !currentPath;
  libraryTitle.textContent = query() ? "Результаты поиска" : currentPath ? folderName(currentPath) : categoryTitle;
  libraryTitle.title = libraryTitle.textContent;
  byId("upload-hint").textContent = currentPath
    ? "Файлы будут загружены в папку «" + folderName(currentPath) + "»."
    : "Перетащите их сюда или выберите на компьютере.";
}

function navigate(path, remember = true) {
  if (path === currentPath && !query()) return;
  if (remember) window.history.pushState(null, "", folderUrl(path));
  if (dialog.open && !operation?.busy) dialog.close();
  currentPath = path;
  clearTimeout(searchTimer);
  manualRefresh = false;
  setRefreshNotice("");
  selection.clear();
  searchTruncated = false;
  search.value = "";
  files = [];
  fileState = "pending";
  setNotice("");
  renderLocation();
  renderFiles();
  libraryTitle.focus({ preventScroll: true });
  refreshFiles();
}

function fileRow(file) {
  const isFolder = file.type === "directory";
  const row = element("tr");
  const selectCell = element("td", "select-cell");
  const checkbox = element("input");
  checkbox.type = "checkbox";
  checkbox.checked = selection.has(entryKey(file));
  checkbox.setAttribute("aria-label", `Выбрать «${file.name}»${file.path ? " в папке " + file.path : ""}`);
  checkbox.addEventListener("change", () => {
    if (checkbox.checked) selection.set(entryKey(file), activeEntry(file));
    else selection.delete(entryKey(file));
    updateSelection();
  });
  selectCell.append(checkbox);
  const nameCell = element("td");
  const type = isFolder ? "" : previewType(file.name);
  const fileCell = isFolder
    ? folderLink(childPath(file.path, file.name), "file-cell folder-link")
    : element(type ? "button" : "div", type ? "file-cell preview-link" : "file-cell");
  if (type) {
    fileCell.type = "button";
    fileCell.setAttribute("aria-label", "Предпросмотр «" + file.name + "»");
    fileCell.addEventListener("click", () => showPreview(file, type));
  }
  const marker = element("span", "file-kind");
  marker.dataset.kind = isFolder ? "folder" : file.kind;
  marker.append(icon(isFolder ? "folder" : file.kind === "other" ? "document" : file.kind));
  if (type === "image") {
    const thumbnail = element("img", "thumbnail");
    thumbnail.alt = "";
    thumbnail.loading = "lazy";
    thumbnail.decoding = "async";
    thumbnail.classList.add("thumbnail-loading");
    thumbnail.addEventListener("load", () => thumbnail.classList.remove("thumbnail-loading"));
    thumbnail.src = apiUrl("/api/preview", { path: file.path, name: file.name });
    marker.append(thumbnail);
  }
  const name = element("span", "file-name", file.name);
  name.dir = "auto";
  name.title = file.name;
  fileCell.append(marker, name);
  nameCell.append(fileCell);
  const size = sizeLabel(entrySize(file));
  const sizeCell = element("td", "size-cell", size);
  const compactSize = element("span", "compact-size", size);
  if (isFolder) {
    sizeCell.dataset.folderSize = entryKey(file);
    compactSize.dataset.folderSize = entryKey(file);
  }
  nameCell.append(compactSize);
  if (query()) {
    const path = folderLink(file.path, "result-path", file.path || "Хранилище");
    path.title = file.path || "Хранилище";
    nameCell.append(path);
  }

  const actionCell = element("td");
  const actions = element("div", "file-actions");
  if (!isFolder) {
    const link = element("a", "download");
    link.href = apiUrl("/api/download", { path: file.path, name: file.name });
    link.title = "Скачать " + file.name;
    link.setAttribute("aria-label", link.title);
    link.append(icon("download"));
    actions.append(link);
  }
  const menu = element("button", "file-menu");
  menu.type = "button";
  menu.title = "Действия для «" + file.name + "»";
  menu.setAttribute("aria-label", menu.title);
  menu.setAttribute("aria-haspopup", "dialog");
  menu.append(icon("more"));
  menu.addEventListener("click", () => openOperation("actions", file, file.path));
  actions.append(menu);
  actionCell.append(actions);
  const modified = Number.isFinite(file.timestamp) ? date.format(file.timestamp) : "—";
  row.append(selectCell, nameCell, sizeCell, element("td", "date-cell", modified), actionCell);
  return row;
}

function renderFiles() {
  const keyword = query();
  const visible = files.filter((file) =>
    file.type === "directory" || category === "all" || file.kind === category
  );
  const comparators = {
    newest: (a, b) => b.timestamp - a.timestamp,
    oldest: (a, b) => a.timestamp - b.timestamp,
    name: () => 0,
    size: (a, b) => (entrySize(b) ?? 0) - (entrySize(a) ?? 0),
  };
  visible.sort((a, b) =>
    (a.type === "directory" ? 0 : 1) - (b.type === "directory" ? 0 : 1)
    || comparators[sort.value](a, b)
    || collator.compare(a.name, b.name)
  );
  visibleFiles = visible;

  const rows = document.createDocumentFragment();
  for (const file of visible) rows.append(fileRow(file));
  fileList.replaceChildren(rows);
  updateSelection();
  byId("file-count").hidden = fileState !== "ready";
  byId("file-count").textContent = number.format(visible.length);
  byId("empty-state").hidden = visible.length > 0;
  byId("new-folder").disabled = fileState !== "ready" || Boolean(keyword);
  byId("search-limit").hidden = !keyword || !searchTruncated;
  if (visible.length > 0) return;

  let title = "Здесь пока пусто";
  let copy = "Создайте папку или загрузите первый файл.";
  if (fileState === "pending") {
    title = "Загружаем список…";
    copy = "";
  } else if (fileState === "error") {
    title = "Не удалось получить список";
    copy = listingError.message;
  } else if (keyword) {
    title = "Совпадений нет";
    copy = "Попробуйте поискать по части имени.";
  } else if (category !== "all") {
    title = "В этой категории пока пусто";
    copy = "Файлы распределяются по категориям автоматически.";
  }
  byId("empty-title").textContent = title;
  byId("empty-copy").textContent = copy;
}

async function refreshFiles(updateSizes = true) {
  const version = ++refreshVersion;
  const keyword = query();
  if (updateSizes) refreshStorageSizes();
  try {
    const url = keyword ? apiUrl("/api/search", { q: keyword }) : apiUrl("/api/files", { path: currentPath });
    const data = await apiJson(url, { cache: "no-store" });
    if (version !== refreshVersion) return;
    files = data.files.map((file) => ({
      ...file,
      path: keyword ? file.path : currentPath,
      kind: getCategory(file.name),
      timestamp: Date.parse(file.modified),
    }));
    fileState = "ready";
    searchTruncated = Boolean(data.truncated);
    const available = new Set(files.map(entryKey));
    for (const key of selection.keys()) if (!available.has(key)) selection.delete(key);
    listingError = null;
  } catch (error) {
    if (version !== refreshVersion) return;
    fileState = "error";
    listingError = error;
    searchTruncated = false;
    files = [];
  }
  const status = byId("server-status");
  const connected = fileState === "ready" || listingError?.status < 500;
  status.dataset.state = connected ? "ready" : "error";
  status.lastElementChild.textContent = connected ? "Локальный сервер" : "Нет связи с сервером";
  renderFiles();
  if (manualRefresh) {
    manualRefresh = false;
    refreshButton.removeAttribute("aria-busy");
    setRefreshNotice(fileState === "ready" ? (keyword ? "Результаты поиска обновлены." : "Список обновлён.") : listingError.message, fileState === "error");
  }
}

function setRefreshNotice(message, failed = false) {
  const notice = byId("refresh-notice");
  notice.dataset.failed = String(failed);
  showNotice(notice, message, manualRefresh);
  if (!manualRefresh) refreshButton.removeAttribute("aria-busy");
}

for (const button of filterButtons) {
  button.addEventListener("click", () => {
    category = button.dataset.filter;
    selection.clear();
    for (const item of filterButtons) {
      if (item === button) item.setAttribute("aria-current", "true");
      else item.removeAttribute("aria-current");
    }
    categoryTitle = button.textContent.trim();
    renderLocation();
    renderFiles();
  });
}
search.addEventListener("input", () => {
  clearTimeout(searchTimer);
  manualRefresh = false;
  setRefreshNotice("");
  refreshVersion++;
  selection.clear();
  files = [];
  searchTruncated = false;
  fileState = "pending";
  renderLocation();
  renderFiles();
  searchTimer = setTimeout(() => refreshFiles(false), query() ? 230 : 0);
});
sort.addEventListener("change", renderFiles);
refreshButton.addEventListener("click", () => {
  if (manualRefresh) return;
  clearTimeout(searchTimer);
  manualRefresh = true;
  refreshButton.setAttribute("aria-busy", "true");
  setRefreshNotice("Обновляем список…");
  refreshFiles();
});
folderUp.addEventListener("click", () => navigate(parentPath(currentPath)));
window.addEventListener("popstate", () => navigate(pathFromLocation(), false));
byId("choose-files").addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", () => {
  enqueueFiles(fileInput.files);
  fileInput.value = "";
});

const operationLabels = {
  mkdir: { title: "Новая папка", name: "Название папки", confirm: "Создать", done: "Папка создана." },
  rename: { title: "Переименование", name: "Новое имя", confirm: "Сохранить", done: "Имя изменено." },
  move: { title: "Перемещение", confirm: "Переместить сюда", done: "Перемещение завершено." },
  delete: { title: "Подтвердите удаление", confirm: "Удалить", done: "Удаление завершено." },
};

function showNotice(notice, message, pending) {
  clearTimeout(noticeTimers.get(notice));
  noticeTimers.delete(notice);
  notice.textContent = message;
  notice.hidden = !message;
  if (message && !pending) {
    noticeTimers.set(notice, setTimeout(() => {
      notice.hidden = true;
      notice.textContent = "";
      noticeTimers.delete(notice);
    }, NOTICE_DURATION));
  }
}

function setNotice(message, pending = false) {
  showNotice(byId("file-notice"), message, pending);
}

function setOperationError(message) {
  const error = byId("operation-error");
  error.textContent = message;
  error.hidden = !message;
}

function updateSelection() {
  const count = visibleFiles.filter((item) => selection.has(entryKey(item))).length;
  selectAll.checked = visibleFiles.length > 0 && count === visibleFiles.length;
  selectAll.indeterminate = count > 0 && count < visibleFiles.length;
  selectAll.disabled = visibleFiles.length === 0;
  byId("bulk-tools").hidden = selection.size === 0;
  byId("bulk-count").textContent = "Выбрано: " + number.format(selection.size);
  byId("bulk-zip").disabled = zipBusy;
}

selectAll.addEventListener("change", () => {
  const checked = selectAll.checked;
  for (const file of visibleFiles) {
    if (checked) selection.set(entryKey(file), activeEntry(file));
    else selection.delete(entryKey(file));
  }
  renderFiles();
});
byId("bulk-clear").addEventListener("click", () => {
  selection.clear();
  renderFiles();
  selectAll.focus();
});
for (const mode of ["move", "delete"]) {
  byId("bulk-" + mode).addEventListener("click", () => {
    openOperation(mode, null, currentPath, [...selection.values()]);
  });
}
byId("bulk-zip").addEventListener("click", () => downloadZip([...selection.values()]));

async function downloadZip(entries) {
  if (zipBusy || entries.length === 0) return;
  zipBusy = true;
  const zipButton = byId("bulk-zip");
  zipButton.textContent = "Готовим ZIP…";
  updateSelection();
  setNotice("Готовим ZIP-архив…", true);
  try {
    const response = await fetch("/api/zip", jsonOptions({ entries }));
    if (response.status === 401) {
      window.location.replace("/login");
      return;
    }
    if (!response.ok) {
      const result = await response.json().catch(() => ({}));
      throw new Error(result.error || "Не удалось собрать архив.");
    }
    const url = URL.createObjectURL(await response.blob());
    const link = element("a");
    link.href = url;
    const encoded = response.headers.get("Content-Disposition")?.split("filename*=UTF-8''")[1];
    link.download = encoded ? decodeURIComponent(encoded) : "FileDock.zip";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
    setNotice("ZIP-архив готов.");
  } catch (error) {
    setNotice(error.message);
  } finally {
    zipBusy = false;
    zipButton.textContent = "Скачать ZIP";
    updateSelection();
  }
}

async function showPreview(file, type) {
  const version = ++previewVersion;
  const params = { path: file.path, name: file.name };
  const source = apiUrl("/api/preview", params);
  byId("preview-title").textContent = file.name;
  byId("preview-download").href = apiUrl("/api/download", params);
  previewContent.replaceChildren();
  previewDialog.showModal();
  if (type === "pdf") {
    await showPdf(source, version);
  } else if (type === "image") {
    const image = element("img");
    image.alt = file.name;
    image.addEventListener("error", () => {
      if (version === previewVersion) previewContent.replaceChildren(element("p", "", "Не удалось открыть изображение."));
    });
    image.src = source;
    previewContent.append(image);
  } else {
    previewContent.append(element("p", "", "Загружаем текст…"));
    try {
      const result = await apiJson(source);
      if (version !== previewVersion || !previewDialog.open) return;
      previewContent.replaceChildren(element("pre", "", result.text));
      if (result.truncated) previewContent.append(element("p", "", "Показаны первые 512 КБ файла."));
    } catch (error) {
      if (version === previewVersion) previewContent.replaceChildren(element("p", "", error.message));
    }
  }
}

async function showPdf(source, version) {
  previewContent.append(element("p", "", "Открываем PDF…"));
  const current = () => version === previewVersion && previewDialog.open;
  try {
    const pdf = await import("/pdfjs/pdf.min.mjs");
    if (!current()) return;
    pdf.GlobalWorkerOptions.workerSrc = "/pdfjs/pdf.worker.min.mjs";
    pdfTask = pdf.getDocument({
      url: source, cMapUrl: "/pdfjs/cmaps/", cMapPacked: true,
      standardFontDataUrl: "/pdfjs/standard_fonts/", wasmUrl: "/pdfjs/wasm/",
      enableXfa: false, isEvalSupported: false,
    });
    const document = await pdfTask.promise;
    if (!current()) return;
    const toolbar = element("div", "pdf-navigation");
    const previous = element("button", "subtle-button", "Назад");
    const label = element("span");
    label.setAttribute("aria-live", "polite");
    const next = element("button", "subtle-button", "Далее");
    const canvas = element("canvas", "pdf-page");
    canvas.setAttribute("aria-label", "Страница PDF");
    toolbar.append(previous, label, next);
    previewContent.replaceChildren(toolbar, canvas);
    let pageNumber = 1;
    async function draw() {
      previous.disabled = next.disabled = true;
      label.textContent = pageNumber + " / " + document.numPages;
      try {
        const page = await document.getPage(pageNumber);
        if (!current()) return;
        const original = page.getViewport({ scale: 1 });
        const viewport = page.getViewport({ scale: Math.min(2, Math.max(1, previewContent.clientWidth) / original.width) });
        const ratio = Math.min(2, window.devicePixelRatio || 1);
        canvas.width = Math.max(1, Math.round(viewport.width * ratio));
        canvas.height = Math.max(1, Math.round(viewport.height * ratio));
        await page.render({ canvas, viewport, transform: ratio === 1 ? null : [ratio, 0, 0, ratio, 0, 0] }).promise;
      } catch {
        if (current()) label.textContent = "Не удалось показать страницу " + pageNumber;
      } finally {
        previous.disabled = pageNumber <= 1;
        next.disabled = pageNumber >= document.numPages;
      }
    }
    previous.addEventListener("click", () => { pageNumber--; draw(); });
    next.addEventListener("click", () => { pageNumber++; draw(); });
    await draw();
  } catch {
    if (current()) previewContent.replaceChildren(element("p", "", "Не удалось открыть PDF. Его можно скачать."));
  }
}

previewDialog.addEventListener("close", () => {
  previewVersion++;
  if (pdfTask) pdfTask.destroy().catch(() => {});
  pdfTask = null;
  previewContent.replaceChildren();
});

function validDestination(selected, destination) {
  const entries = selected.entries || [{ path: selected.path, ...selected.entry }];
  return entries.some((entry) => destination !== entry.path) && entries.every((entry) => {
    if (entry.type !== "directory") return true;
    const source = childPath(entry.path, entry.name);
    return destination !== source && !destination.startsWith(source + "/");
  });
}

function updateOperationButtons() {
  operationCancel.disabled = operation.busy;
  operationName.disabled = operation.busy;
  deletePassword.disabled = operation.busy;
  movePicker.disabled = operation.busy;
  operationConfirm.disabled = operation.busy || (operation.mode === "move" &&
    (!operation.destinationReady || !validDestination(operation, operation.destination)));
}

function openOperation(mode, entry, path = currentPath, entries = null) {
  const selected = { mode, entry, path, entries, busy: false, destination: path, destinationReady: false, pickerVersion: 0 };
  operation = selected;
  const labels = operationLabels[mode];
  byId("operation-title").textContent = labels?.title || entry.name;
  const copy = byId("operation-copy");
  let detail = "";
  if (mode === "move") detail = entries
    ? "Выберите папку назначения для выбранных объектов (" + entries.length + ")."
    : "Выберите папку для «" + entry.name + "».";
  if (mode === "delete") {
    detail = entries
      ? "Выбранные файлы и пустые папки будут удалены без корзины (" + entries.length + ")."
      : entry.type === "directory"
      ? "Пустая папка «" + entry.name + "» будет удалена."
      : "Файл «" + entry.name + "» будет удалён без корзины.";
  }
  copy.textContent = detail;
  copy.hidden = !detail;
  byId("operation-choices").hidden = mode !== "actions";
  byId("operation-choices").querySelector('[data-operation="zip"]').hidden = entry?.type !== "directory";
  byId("operation-name-field").hidden = !labels?.name;
  byId("operation-name-label").textContent = labels?.name || "";
  operationName.required = Boolean(labels?.name);
  operationName.value = mode === "rename" ? entry.name : "";
  byId("delete-password-field").hidden = mode !== "delete";
  deletePassword.required = mode === "delete";
  deletePassword.value = "";
  movePicker.hidden = mode !== "move";
  operationConfirm.hidden = !labels;
  operationConfirm.textContent = labels?.confirm || "";
  operationConfirm.classList.toggle("danger-button", mode === "delete");
  setOperationError("");
  updateOperationButtons();
  if (!dialog.open) dialog.showModal();
  if (labels?.name) {
    operationName.focus();
    operationName.select();
  } else if (mode === "actions") {
    byId("operation-choices").firstElementChild.focus();
  } else if (mode === "delete") {
    deletePassword.focus();
  } else {
    operationCancel.focus();
  }
  if (mode === "move") loadMoveFolders(selected, selected.path);
}

async function loadMoveFolders(selected, path, focusList = false) {
  if (operation !== selected || selected.busy) return;
  const version = ++selected.pickerVersion;
  selected.destination = path;
  selected.destinationReady = false;
  renderBreadcrumb(byId("move-breadcrumb"), path, selected);
  moveFolders.replaceChildren();
  moveStatus.textContent = "Загружаем папки…";
  moveStatus.tabIndex = -1;
  if (focusList) moveStatus.focus({ preventScroll: true });
  setOperationError("");
  updateOperationButtons();
  let moveFocus;
  try {
    const listing = await getListing(path);
    if (operation !== selected || selected.pickerVersion !== version || !dialog.open) return;
    moveFocus = focusList && document.activeElement === moveStatus;
    const folders = listing.files.filter((entry) => entry.type === "directory")
      .sort((a, b) => collator.compare(a.name, b.name));
    for (const folder of folders) {
      const destination = childPath(path, folder.name);
      const button = element("button", "move-folder");
      button.type = "button";
      const entries = selected.entries || [{ path: selected.path, ...selected.entry }];
      button.disabled = entries.some((entry) => entry.type === "directory" &&
        destination === childPath(entry.path, entry.name));
      button.append(icon("folder"), element("span", "", folder.name));
      button.addEventListener("click", () => loadMoveFolders(selected, destination, true));
      moveFolders.append(button);
    }
    selected.destinationReady = true;
    moveStatus.textContent = folders.length ? "" : "Вложенных папок нет.";
  } catch (error) {
    if (operation !== selected || selected.pickerVersion !== version || !dialog.open) return;
    moveFocus = focusList && document.activeElement === moveStatus;
    moveStatus.textContent = "";
    setOperationError(error.message);
  }
  updateOperationButtons();
  if (moveFocus) {
    const next = moveFolders.querySelector("button:not(:disabled)") ||
      (operationConfirm.disabled ? operationCancel : operationConfirm);
    next.focus();
  }
}

byId("new-folder").addEventListener("click", () => openOperation("mkdir"));
for (const button of document.querySelectorAll("[data-operation]")) {
  button.addEventListener("click", () => {
    if (operation?.mode !== "actions") return;
    if (button.dataset.operation === "zip") {
      const entry = activeEntry(operation.entry);
      dialog.close();
      downloadZip([entry]);
    } else {
      openOperation(button.dataset.operation, operation.entry, operation.path);
    }
  });
}
operationCancel.addEventListener("click", () => dialog.close());
operationName.addEventListener("input", () => setOperationError(""));
deletePassword.addEventListener("input", () => setOperationError(""));
dialog.addEventListener("cancel", (event) => {
  if (operation?.busy) event.preventDefault();
});
dialog.addEventListener("close", () => {
  if (!dialog.open) {
    deletePassword.value = "";
    operation = null;
  }
});

operationForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const selected = operation;
  if (!selected || selected.mode === "actions" || operationConfirm.disabled) return;
  selected.busy = true;
  setOperationError("");
  updateOperationButtons();
  const payload = selected.entries ? { entries: selected.entries } : { path: selected.path, name: selected.entry?.name ?? operationName.value };
  if (selected.mode === "rename") payload.newName = operationName.value;
  if (selected.mode === "move") payload.destination = selected.destination;
  if (selected.mode === "delete") payload.password = deletePassword.value;
  try {
    const action = selected.entries ? "bulk-" + selected.mode : selected.mode;
    const result = await apiJson("/api/" + action, jsonOptions(payload));
    dialog.close();
    if (selected.entries) {
      if (!result.errors.length) selection.clear();
      const problems = result.errors.slice(0, 4).map((entry) => entry.name + " — " + entry.error);
      if (result.errors.length > problems.length) problems.push("Ещё ошибок: " + (result.errors.length - problems.length));
      setNotice("Готово: " + result.completed + ". " + problems.join(" "));
    } else {
      selection.delete(childPath(selected.path, selected.entry?.name ?? operationName.value));
      setNotice(operationLabels[selected.mode].done);
    }
    await refreshFiles();
    if (!dialog.open) libraryTitle.focus({ preventScroll: true });
  } catch (error) {
    if (operation !== selected || !dialog.open) return;
    selected.busy = false;
    setOperationError(error.message);
    updateOperationButtons();
    if (selected.mode === "delete") {
      deletePassword.value = "";
      deletePassword.focus();
    }
  }
});

function enqueueFiles(selected) {
  if (!selected.length) return;
  if (!uploading) transferList.replaceChildren();
  transferPanel.hidden = false;
  clearTransfers.hidden = true;
  for (const file of selected) {
    const row = element("li", "transfer-row");
    const name = element("strong", "", file.name);
    name.title = file.name;
    const target = element("div", "transfer-file");
    target.append(name);
    if (currentPath) {
      const destination = element("small", "transfer-destination", currentPath);
      destination.title = currentPath;
      target.append(destination);
    }
    const status = element("span", "", "В очереди");
    const progress = element("progress");
    progress.max = 100;
    progress.value = 0;
    progress.setAttribute("aria-label", "Загрузка " + file.name);
    row.append(target, status, progress);
    transferList.append(row);
    uploadQueue.push({ file, row, name, status, progress, path: currentPath });
  }
  if (!uploading) processUploads();
}

function upload({ file, status, progress, path }) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", apiUrl("/api/upload", { path, name: file.name }));
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.responseType = "json";
    request.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable && event.total > 0) {
        const percent = Math.floor(event.loaded * 100 / event.total);
        progress.value = percent;
        status.textContent = percent === 100 ? "Сохраняем…" : percent + "%";
      }
    });
    request.addEventListener("load", () => {
      if (request.status === 401) window.location.replace("/login");
      if (request.status === 201 && request.response) resolve(request.response);
      else reject(new Error(request.response?.error || "Не удалось загрузить файл."));
    });
    request.addEventListener("error", () => reject(new Error("Соединение прервалось.")));
    status.textContent = "Загружаем…";
    request.send(file);
  });
}

async function processUploads() {
  uploading = true;
  let saved = 0;
  let failed = 0;
  while (uploadQueue.length) {
    const job = uploadQueue.shift();
    try {
      const stored = await upload(job);
      if (stored.name !== job.file.name) {
        job.name.textContent = stored.name;
        job.name.title = stored.name;
        job.status.textContent = "Сохранён под новым именем";
      } else {
        job.status.textContent = "Сохранён";
      }
      saved++;
      if (job.path === currentPath || query()) refreshFiles(false);
    } catch (error) {
      job.status.textContent = error.message;
      job.row.dataset.status = "error";
      failed++;
    }
    job.progress.hidden = true;
  }
  uploading = false;
  if (saved > 0) refreshStorageSizes();
  clearTransfers.hidden = false;
  byId("announcement").textContent = "Сохранено файлов — " + saved + ". Ошибок — " + failed + ".";
}

clearTransfers.addEventListener("click", () => {
  transferPanel.hidden = true;
  transferList.replaceChildren();
  byId("choose-files").focus();
});

function draggingFiles(event) {
  return Array.from(event.dataTransfer?.types || []).includes("Files");
}

dropZone.addEventListener("dragenter", (event) => {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  dragDepth++;
  dropZone.classList.add("is-dragging");
});
dropZone.addEventListener("dragover", (event) => {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "copy";
});
dropZone.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) dropZone.classList.remove("is-dragging");
});
dropZone.addEventListener("drop", (event) => {
  if (!draggingFiles(event)) return;
  event.preventDefault();
  dragDepth = 0;
  dropZone.classList.remove("is-dragging");
  const items = Array.from(event.dataTransfer.items || []);
  const hasDirectory = items.some((item) => item.webkitGetAsEntry?.()?.isDirectory);
  if (hasDirectory) {
    byId("announcement").textContent = "Папки не загружаются. Выберите файлы внутри папки.";
    const row = element("li", "transfer-row");
    row.dataset.status = "error";
    row.append(element("strong", "", "Папка пропущена"), element("span", "", "Выберите файлы внутри неё."));
    const droppedFiles = items
      .filter((item) => !item.webkitGetAsEntry?.()?.isDirectory)
      .map((item) => item.getAsFile())
      .filter(Boolean);
    enqueueFiles(droppedFiles);
    transferList.append(row);
    transferPanel.hidden = false;
    clearTransfers.hidden = uploading;
    return;
  }
  enqueueFiles(event.dataTransfer.files);
});
for (const eventName of ["dragover", "drop"]) {
  window.addEventListener(eventName, (event) => {
    if (draggingFiles(event) && !event.defaultPrevented) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "none";
    }
  });
}

renderLocation();
renderFiles();
refreshFiles();
