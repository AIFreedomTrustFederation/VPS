// Browser wiring for the read-only mailbox viewer. Loads the same render and
// fetch helpers the Node tests exercise; the token is kept in memory only.
import { fetchMailbox, renderMailbox } from '/v1/mailbox/ui.js';

const form = document.getElementById('form');
const tokenInput = document.getElementById('token');
const status = document.getElementById('status');
const box = document.getElementById('mailbox');

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  const token = tokenInput.value;
  tokenInput.value = '';
  status.textContent = 'Loading…';
  box.textContent = '';
  const { status: code, json } = await fetchMailbox(token);
  if (code === 200 && json && Array.isArray(json.messages)) {
    status.textContent = `${json.count} message(s)`;
    box.innerHTML = renderMailbox(json.messages);
  } else if (code === 401) {
    status.textContent = 'Unauthorized: check the mailbox token.';
  } else if (code === 0) {
    status.textContent = 'Cannot reach this node.';
  } else {
    status.textContent = `Mailbox unavailable (HTTP ${code}).`;
  }
});
