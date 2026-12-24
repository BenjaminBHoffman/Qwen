"use strict";
// Qwen on a paired phone or PC: hold to talk (or type), hear the answer, and answer approvals.
const $ = (id) => document.getElementById(id);
let recorder = null, chunks = [];

async function call(path, options = {}) {
  const response = await fetch(path, { credentials: "same-origin", ...options });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) { const error = new Error(data.error || `Qwen answered ${response.status}.`); error.status = response.status; throw error; }
  return data;
}

function show(id) { for (const name of ["pair", "talk"]) $(name).hidden = name !== id; }

function item(text, actions) {
  const li = document.createElement("li");
  li.textContent = text;
  if (actions) { const row = document.createElement("div"); row.className = "actions"; actions.forEach((a) => row.appendChild(a)); li.appendChild(row); }
  return li;
}

function button(label, handler) { const b = document.createElement("button"); b.textContent = label; b.addEventListener("click", handler); return b; }

async function refresh() {
  let status;
  try { status = await call("/remote/api/status"); } catch (error) { if (error.status === 401) { show("pair"); } return; }
  show("talk");
  const approvals = $("approvals"); approvals.replaceChildren();
  for (const a of status.approvals) {
    approvals.appendChild(item(a.title, [button("Approve", () => decide(a.id, true)), button("Decline", () => decide(a.id, false))]));
  }
  if (!status.approvals.length) approvals.appendChild(Object.assign(item("Nothing."), { className: "muted" }));
  const projects = $("projects"); projects.replaceChildren();
  for (const p of status.projects) projects.appendChild(item(`${p.title}: ${p.status}, ${p.done} of ${p.total} milestones` + (p.question ? `. It asks: ${p.question}` : "")));
  if (!status.projects.length) projects.appendChild(Object.assign(item("None yet."), { className: "muted" }));
}

async function decide(id, approved) {
  try { await call("/remote/api/decide", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id, approved }) }); } catch (error) { $("reply").textContent = error.message; }
  refresh();
}

async function send(body, type) {
  $("orb").className = "thinking";
  try {
    const answer = await call("/remote/api/turn", { method: "POST", headers: { "Content-Type": type }, body });
    $("heard").textContent = answer.heard ? `You said: ${answer.heard}` : "";
    $("reply").textContent = answer.reply;
    if (answer.audio) {
      const audio = new Audio(`data:audio/wav;base64,${answer.audio}`);
      $("orb").className = "speaking";
      audio.addEventListener("ended", () => { $("orb").className = ""; });
      await audio.play().catch(() => { $("orb").className = ""; });
    } else { $("orb").className = ""; }
  } catch (error) { $("reply").textContent = error.message; $("orb").className = ""; }
  refresh();
}

async function startRecording() {
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true } });
    recorder = new MediaRecorder(stream); chunks = [];
    recorder.addEventListener("dataavailable", (event) => chunks.push(event.data));
    recorder.addEventListener("stop", () => {
      stream.getTracks().forEach((track) => track.stop());
      const blob = new Blob(chunks, { type: recorder.mimeType || "audio/webm" });
      if (blob.size > 1000) send(blob, blob.type.split(";")[0]);
    });
    recorder.start(); $("hold").classList.add("on"); $("hold").textContent = "Listening… let go to send";
  } catch (error) { $("reply").textContent = "The microphone isn't available here; type instead."; }
}

function stopRecording() {
  if (recorder && recorder.state === "recording") recorder.stop();
  $("hold").classList.remove("on"); $("hold").textContent = "Hold to talk";
}

document.addEventListener("DOMContentLoaded", () => {
  $("pair-button").addEventListener("click", async () => {
    $("pair-error").textContent = "";
    try { await call("/remote/pair", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: $("code").value, name: $("device").value || "Phone" }) }); refresh(); }
    catch (error) { $("pair-error").textContent = error.message; }
  });
  const hold = $("hold");
  hold.addEventListener("pointerdown", (event) => { event.preventDefault(); startRecording(); });
  for (const name of ["pointerup", "pointerleave", "pointercancel"]) hold.addEventListener(name, stopRecording);
  $("type-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const text = $("typed").value.trim();
    if (text) { $("typed").value = ""; send(JSON.stringify({ text }), "application/json"); }
  });
  refresh(); setInterval(refresh, 15000);
});
