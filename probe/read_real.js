let out = {};
try {
  if (eda.sch_Document && eda.sch_Document.waitForAllDocsConsistent) {
    await eda.sch_Document.waitForAllDocsConsistent();
    out.consistent = true;
  }
} catch(e) { out.consistErr = String(e.message||e); }
try {
  const nl = await eda.sch_Netlist.getNetlist();
  out.nlType = typeof nl;
  out.nlLen = typeof nl === 'string' ? nl.length : -1;
  out.nlSample = typeof nl === 'string' ? nl.slice(0, 900) : JSON.stringify(nl).slice(0,900);
} catch(e) { out.nlErr = String(e.message||e); }
return out;
