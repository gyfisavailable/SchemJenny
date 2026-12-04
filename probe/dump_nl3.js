const out = {};
try { await eda.sch_Document.waitForAllDocsConsistent(); } catch(e) { out.cerr = String(e.message||e); }
try {
  const f = await eda.sch_ManufactureData.getNetlistFile({ netlistType: 'Protel2' });
  if (!f) { out.fileNull = true; return out; }
  out.keys = Object.keys(f || {});
  let text = null;
  if (typeof f.text === 'function') text = await f.text();
  else if (typeof f === 'string') text = f;
  else if (f.data) text = f.data;
  out.type = typeof text;
  out.len = text ? String(text).length : -1;
  out.head = text ? String(text).slice(0, 200) : null;
  if (typeof text === 'string' && text.length > 100) out.nl = text;
} catch(e) { out.err = String(e.message||e); }
return out;
