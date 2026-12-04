const out = {};
try {
  if (eda.sch_Document.waitForAllDocsConsistent) { await eda.sch_Document.waitForAllDocsConsistent(); out.consistent = true; }
} catch(e) { out.cerr = String(e.message||e); }
try { out.nl = await eda.sch_Netlist.getNetlist('Protel2'); } catch(e) { out.nerr = String(e.message||e); }
return out;
