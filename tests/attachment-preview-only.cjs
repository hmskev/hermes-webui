const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/ui.js','utf8');
const code = source.slice(source.indexOf('function _outboundAttachmentCard('),source.indexOf('function _stampOutboundAttachments('));
const ctx = {esc: s => String(s).replaceAll('&','&amp;').replaceAll('"','&quot;')};
vm.createContext(ctx); vm.runInContext(code,ctx);
for (const mime of ['image/png','image/jpeg','image/gif','image/webp']) {
 const html = ctx._outboundAttachmentCard({id:'a'.repeat(32),name:'test.png',mime,size:42},'test-session');
 assert.match(html, /<img class="msg-media-img"/);
 assert.doesNotMatch(html,/target="_blank"/);
 assert.doesNotMatch(html,/<a[^>]*><img/);
 assert.match(html,/download="test.png"/);
 assert.equal((html.match(/<a /g)||[]).length,1);
}
const pdf = ctx._outboundAttachmentCard({id:'b'.repeat(32),name:'test.pdf',mime:'application/pdf',size:42},'test-session');
assert.match(pdf,/download="test.pdf"/);
assert.doesNotMatch(pdf,/<img/);
console.log('PASS: image preview has no navigational wrapper; downloads preserved for images and PDF');
