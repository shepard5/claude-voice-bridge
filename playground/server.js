const http = require('http');
const fs = require('fs');
const path = require('path');

const PORT = process.env.PORT || 4173;

const transcript = [];
let nextId = 1;
const sseClients = new Set();

function broadcast(entry) {
  const payload = `data: ${JSON.stringify(entry)}\n\n`;
  for (const res of sseClients) res.write(payload);
}

function sendJson(res, status, body) {
  const data = JSON.stringify(body);
  res.writeHead(status, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(data),
  });
  res.end(data);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let raw = '';
    req.on('data', (chunk) => (raw += chunk));
    req.on('end', () => resolve(raw));
    req.on('error', reject);
  });
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://${req.headers.host}`);

  if (req.method === 'GET' && url.pathname === '/') {
    const html = fs.readFileSync(path.join(__dirname, 'public', 'index.html'));
    res.writeHead(200, { 'Content-Type': 'text/html' });
    return res.end(html);
  }

  if (req.method === 'GET' && url.pathname === '/api/transcript') {
    return sendJson(res, 200, transcript);
  }

  if (req.method === 'DELETE' && url.pathname === '/api/transcript') {
    transcript.length = 0;
    broadcast({ type: 'clear' });
    return sendJson(res, 200, { ok: true });
  }

  if (req.method === 'POST' && url.pathname === '/api/transcript') {
    let body;
    try {
      body = JSON.parse(await readBody(req));
    } catch {
      return sendJson(res, 400, { error: 'invalid JSON body' });
    }
    const role = body.role === 'assistant' ? 'assistant' : 'user';
    const text = typeof body.text === 'string' ? body.text.trim() : '';
    if (!text) return sendJson(res, 400, { error: 'text is required' });

    const entry = { id: nextId++, role, text, ts: Date.now(), type: 'entry' };
    transcript.push(entry);
    broadcast(entry);
    return sendJson(res, 201, entry);
  }

  if (req.method === 'GET' && url.pathname === '/events') {
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-cache',
      Connection: 'keep-alive',
    });
    res.write('\n');
    sseClients.add(res);
    req.on('close', () => sseClients.delete(res));
    return;
  }

  res.writeHead(404, { 'Content-Type': 'text/plain' });
  res.end('not found');
});

server.listen(PORT, () => {
  console.log(`Transcript panel: http://localhost:${PORT}`);
});
