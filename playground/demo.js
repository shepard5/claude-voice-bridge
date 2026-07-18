const PORT = process.env.PORT || 4173;
const BASE = `http://localhost:${PORT}`;

const script = [
  ['user', "Hey, can you check what's on my calendar today?"],
  ['assistant', 'Sure — one moment while I look that up.'],
  ['assistant', 'You have a 10am standup and a 2pm dentist appointment.'],
  ['user', 'Great, thanks. Remind me an hour before the dentist.'],
  ['assistant', 'Done — I’ll remind you at 1pm.'],
];

async function post(role, text) {
  await fetch(`${BASE}/api/transcript`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ role, text }),
  });
  console.log(`[${role}] ${text}`);
}

async function run() {
  for (const [role, text] of script) {
    await post(role, text);
    await new Promise((r) => setTimeout(r, 1500));
  }
}

run();
