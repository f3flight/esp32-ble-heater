const DEFAULT_BASE = "00000000-0000-0000-0000-00000000";
const STORAGE_KEY  = "heater_uuid_base";
const DEVICE_KEY   = "heater_saved_device";
const MODES = ["OFF", "LOW", "MED", "HIGH"];

const $ = (id) => document.getElementById(id);
let device, ctrlChar, statChar, timeChar;
let enabled = false;
let target = 21.0;
let fanOverride = 0; // 0=Auto, 1..3=Speed
let actualFan = 0;   // 0=Off, 1..3=Running fan speed
let autoReconnect = false;
let connecting = false;
let heartbeatTimer = null;
const CMD_SHUTDOWN = 0xFF;
let shutdownArmTimer = null;

function loadUuidBase() {
  const hashMatch = location.hash.match(/base=([0-9a-f-]{32})/i);
  if (hashMatch) {
    localStorage.setItem(STORAGE_KEY, hashMatch[1].toLowerCase());
    history.replaceState(null, "", location.pathname + location.search);
  }
  return localStorage.getItem(STORAGE_KEY) || "";
}

function loadSavedDevice() {
  try {
    return JSON.parse(localStorage.getItem(DEVICE_KEY) || "null");
  } catch {
    return null;
  }
}

function saveDeviceInfo(dev) {
  localStorage.setItem(DEVICE_KEY, JSON.stringify({ id: dev.id }));
  renderSavedDevice();
}

function clearSavedDevice() {
  localStorage.removeItem(DEVICE_KEY);
  autoReconnect = false;
  if (device?.gatt?.connected) {
    device.gatt.disconnect();
  }
  device = null;
  renderSavedDevice();
  logMsg("Saved device cleared.");
}

function renderSavedDevice() {
  const hasSaved = Boolean(device || loadSavedDevice());
  $("deviceLabel").textContent = hasSaved ? "Device: Saved" : "Device: None";
  $("forgetBtn").disabled = !hasSaved;
}

const getBase = () => ($("baseInput").value.trim().toLowerCase() || DEFAULT_BASE);
const uuids = () => {
  const b = getBase();
  return {
    svc:  `${b}0000`,
    ctrl: `${b}0001`,
    stat: `${b}0002`,
    time: `${b}0003`,
  };
};

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("./sw.js").catch(() => {});
}

const logMsg = (msg) => { $("statusLog").textContent = msg; };

function stopHeartbeat() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
}

function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(async () => {
    if (!timeChar || !device?.gatt?.connected || document.visibilityState !== "visible") return;
    try {
      await timeChar.writeValueWithResponse(new Uint8Array([0]));
    } catch (_) {}
  }, 4000);
}

function resetShutdownBtn() {
  if (shutdownArmTimer) {
    clearTimeout(shutdownArmTimer);
    shutdownArmTimer = null;
  }
  const btn = $("shutdownBtn");
  btn.textContent = "Shutdown Pi";
  btn.classList.remove("arming");
}

function renderUI(connected) {
  $("connBadge").textContent = connected ? "Connected" : "Disconnected";
  $("connBadge").className = connected ? "badge ok" : "badge";
  $("connectBtn").textContent = connected ? "Disconnect" : "Connect Bluetooth";
  $("downBtn").disabled = !connected;
  $("upBtn").disabled = !connected;
  $("powerBtn").disabled = !connected;
  $("shutdownBtn").disabled = !connected;

  document.querySelectorAll(".seg-btn").forEach((btn) => {
    const num = Number(btn.dataset.fan);
    btn.disabled = !connected;
    btn.classList.toggle("active", num === fanOverride);
    btn.classList.toggle("running", connected && num > 0 && num === actualFan);
  });

  $("targetVal").textContent = `${target.toFixed(1)}°C`;
  $("powerBtn").textContent = enabled ? "Heater: ON" : "Heater: OFF";
  $("powerBtn").className = enabled ? "power on" : "power";

  if (!connected) {
    resetShutdownBtn();
    actualFan = 0;
    $("curTemp").textContent = "--.-°C";
    $("outTemp").textContent = "--.-°C";
    $("rhVal").textContent = "--%";
    $("co2Val").textContent = "----";
    $("modeBadge").textContent = "OFF";
    $("modeBadge").className = "badge";
  }
}

function parseStatus(dv) {
  if (dv.byteLength < 10) return;
  const indoorRaw = dv.getInt16(0, true);
  const outdoorRaw = dv.getInt16(2, true);
  const rhRaw = dv.getUint8(4);
  const co2Raw = dv.getUint16(5, true);
  const modeIdx = dv.getUint8(7);
  const val = dv.getUint8(8);
  actualFan = dv.getUint8(9);

  $("curTemp").textContent = indoorRaw === -32768 ? "--.-°C" : `${(indoorRaw / 100).toFixed(1)}°C`;
  $("outTemp").textContent = outdoorRaw === -32768 ? "--.-°C" : `${(outdoorRaw / 100).toFixed(1)}°C`;
  $("rhVal").textContent = rhRaw === 255 ? "--%" : `${rhRaw}%`;
  $("co2Val").textContent = co2Raw === 65535 ? "----" : `${co2Raw}ppm`;

  const label = modeIdx === 1 ? `LOW (${val}%)` : (MODES[modeIdx] || "OFF");
  $("modeBadge").textContent = label;
  $("modeBadge").className = modeIdx > 0 ? "badge heat" : "badge";

  document.querySelectorAll(".seg-btn").forEach((btn) => {
    const num = Number(btn.dataset.fan);
    btn.classList.toggle("running", num > 0 && num === actualFan);
  });
}

async function shutdownPi() {
  if (!ctrlChar) return;
  try {
    const buf = new ArrayBuffer(3);
    const dv = new DataView(buf);
    dv.setUint8(0, CMD_SHUTDOWN);
    dv.setInt8(1, 0);
    dv.setUint8(2, 0);
    await ctrlChar.writeValueWithResponse(buf);

    autoReconnect = false;
    stopHeartbeat();
    resetShutdownBtn();
    $("shutdownBtn").disabled = true;
    logMsg("Shutting down Pi... Wait for green LED to stop blinking.");

    if (device?.gatt?.connected) {
      device.gatt.disconnect();
    }
  } catch (err) {
    resetShutdownBtn();
    logMsg(`Shutdown failed: ${err.message || "BLE write error"}`);
  }
}

async function writeControl() {
  if (!ctrlChar) return;
  const buf = new ArrayBuffer(3);
  const dv = new DataView(buf);
  dv.setUint8(0, enabled ? 1 : 0);
  dv.setInt8(1, Math.round(target * 2));
  dv.setUint8(2, fanOverride);
  await ctrlChar.writeValueWithResponse(buf);
  renderUI(true);
}

function bindDeviceEvents(dev) {
  if (dev._heaterBound) return;
  dev._heaterBound = true;
  dev.addEventListener("gattserverdisconnected", () => {
    stopHeartbeat();
    ctrlChar = statChar = timeChar = null;
    renderUI(false);
    logMsg("Disconnected.");
  });
}

async function connectGatt() {
  if (!device || connecting) return;
  connecting = true;
  let step = "1. gatt.connect";
  try {
    const { svc: SVC_UUID, ctrl: CTRL_UUID, stat: STAT_UUID, time: TIME_UUID } = uuids();
    logMsg(step);
    const server = await device.gatt.connect();

    step = "2. getPrimaryService";
    logMsg(step);
    const service = await server.getPrimaryService(SVC_UUID);

    step = "3. getCharacteristic";
    logMsg(step);
    ctrlChar = await service.getCharacteristic(CTRL_UUID);
    statChar = await service.getCharacteristic(STAT_UUID);
    timeChar = await service.getCharacteristic(TIME_UUID);

    step = "4. write time";
    logMsg(step);
    const timeBuf = new ArrayBuffer(4);
    new DataView(timeBuf).setUint32(0, Math.floor(Date.now() / 1000), true);
    await timeChar.writeValueWithResponse(timeBuf);

    step = "5. read ctrl/stat";
    logMsg(step);
    const ctrlDv = await ctrlChar.readValue();
    enabled = Boolean(ctrlDv.getUint8(0));
    target = ctrlDv.getInt8(1) / 2.0;
    fanOverride = ctrlDv.getUint8(2);
    parseStatus(await statChar.readValue());

    step = "6. startNotifications";
    logMsg(step);
    await statChar.startNotifications();
    statChar.addEventListener("characteristicvaluechanged", (e) => {
      parseStatus(e.target.value);
    });

    saveDeviceInfo(device);
    autoReconnect = true;
    startHeartbeat();
    renderUI(true);
    logMsg("Clock synced & ready.");
  } catch (err) {
    logMsg(`[${step}] ${err.message || "Connection failed"}`);
  } finally {
    connecting = false;
  }
}

function waitForAdvertisement(dev, timeoutMs = 3000) {
  if (!dev.watchAdvertisements) return Promise.resolve();
  return new Promise((resolve) => {
    const ac = new AbortController();
    const timer = setTimeout(() => {
      ac.abort();
      resolve();
    }, timeoutMs);
    dev.addEventListener(
      "advertisementreceived",
      () => {
        clearTimeout(timer);
        ac.abort();
        resolve();
      },
      { once: true, signal: ac.signal }
    );
    dev.watchAdvertisements({ signal: ac.signal }).catch(() => {
      clearTimeout(timer);
      resolve();
    });
  });
}

async function restoreSavedDevice() {
  if (device) {
    await connectGatt();
    return Boolean(device?.gatt?.connected);
  }
  const saved = loadSavedDevice();
  if (!saved || !navigator.bluetooth?.getDevices) return false;
  try {
    const permitted = await navigator.bluetooth.getDevices();
    const match = permitted.find((d) => d.id === saved.id);
    if (!match) return false;
    device = match;
    bindDeviceEvents(device);
    logMsg("Scanning for saved device...");
    await waitForAdvertisement(device, 3000);
    await connectGatt();
    return Boolean(device?.gatt?.connected);
  } catch {
    return false;
  }
}

async function connect() {
  if (await restoreSavedDevice()) return;
  try {
    const { svc: SVC_UUID } = uuids();
    logMsg("Scanning...");
    device = await navigator.bluetooth.requestDevice({
      filters: [{ services: [SVC_UUID] }]
    });
    bindDeviceEvents(device);
    await connectGatt();
  } catch (err) {
    logMsg(`[scan] ${err.message || "Scan cancelled"}`);
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") {
    stopHeartbeat();
    if (device?.gatt?.connected) {
      device.gatt.disconnect();
    }
  } else if (document.visibilityState === "visible") {
    if (autoReconnect && device && !device.gatt.connected) {
      connectGatt();
    }
  }
});

$("connectBtn").onclick = () => {
  if (device?.gatt?.connected) {
    autoReconnect = false;
    stopHeartbeat();
    device.gatt.disconnect();
  } else {
    connect();
  }
};
$("forgetBtn").onclick = clearSavedDevice;
$("downBtn").onclick   = () => { target = Math.max(10, target - 0.5); writeControl(); };
$("upBtn").onclick     = () => { target = Math.min(28, target + 0.5); writeControl(); };
$("powerBtn").onclick  = () => { enabled = !enabled; writeControl(); };

$("baseInput").value = loadUuidBase();
$("baseInput").addEventListener("input", (e) => {
  localStorage.setItem(STORAGE_KEY, e.target.value.trim().toLowerCase());
});

document.querySelectorAll(".seg-btn").forEach((btn) => {
  btn.onclick = () => {
    fanOverride = Number(btn.dataset.fan);
    writeControl();
  };
});

$("shutdownBtn").onclick = () => {
  const btn = $("shutdownBtn");
  if (!btn.classList.contains("arming")) {
    btn.classList.add("arming");
    btn.textContent = "Tap again to Shutdown Pi";
    shutdownArmTimer = setTimeout(resetShutdownBtn, 4000);
    return;
  }
  shutdownPi();
};

renderSavedDevice();
restoreSavedDevice();
