import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { setTimeout } from "node:timers/promises";

const [profile, account, balance, customer] = process.argv.slice(2);
const chrome = spawn("C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe", [
  "--headless=new", "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
  "--disable-background-networking", "--disable-sync", "--disable-component-update", "--no-proxy-server",
  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
  "--user-data-dir=" + profile, "about:blank",
], { windowsHide: true, stdio: "ignore" });

async function wait(check, message) {
  for (let attempt = 0; attempt < 110; attempt++) {
    const result = await check();
    if (result) return result;
    await setTimeout(80);
  }
  throw new Error(message);
}

let socket;
let serial = 0;
try {
  const port = await wait(async () => {
    try {
      return Number((await readFile(join(profile, "DevToolsActivePort"), "utf8")).split("\n")[0]);
    } catch {
      return 0;
    }
  }, "Chrome no abrió su perfil ficticio");
  const targets = await fetch("http://127.0.0.1:" + port + "/json/list").then(response => response.json());
  socket = new WebSocket(targets.find(target => target.type === "page").webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  function call(method, params = {}) {
    const id = ++serial;
    return new Promise((resolve, reject) => {
      const receive = event => {
        const response = JSON.parse(event.data);
        if (response.id !== id) return;
        socket.removeEventListener("message", receive);
        if (response.error) reject(new Error(response.error.message));
        else resolve(response.result);
      };
      socket.addEventListener("message", receive);
      socket.send(JSON.stringify({ id, method, params }));
    });
  }

  await call("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  const path = "/fiados/" + account;
  const opened = await call("Page.navigate", { url: "http://127.0.0.1:18826" + path });
  if (opened.errorText) throw new Error(opened.errorText);
  const view = await wait(async () => {
    const output = await call("Runtime.evaluate", {
      expression: '({path:location.pathname,width:innerWidth,customer:document.body?.innerText.includes('
        + JSON.stringify(customer) + '),balance:document.querySelector("[data-account-balance]")?.textContent.trim()})',
      returnByValue: true,
    });
    const result = output.result.value;
    return result?.path === path && result.customer && result.balance && result;
  }, "El visor móvil no mostró la cuenta ficticia " + account);
  const digits = view.balance.replace(/\D/g, "");
  if (view.width !== 390 || ![balance, balance + "00"].includes(digits)) {
    throw new Error("Vista móvil o saldo distinto: " + JSON.stringify(view));
  }
  console.log("Chrome móvil 390 × 844 · cuenta=" + account + " · saldo=" + view.balance);
  await Promise.race([call("Browser.close"), setTimeout(500)]);
} finally {
  if (socket) socket.close();
  if (chrome.exitCode === null) chrome.kill();
}
