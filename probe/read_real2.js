let out = {};
try {
  const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
  out.pages = JSON.stringify(pages).slice(0, 1200);
} catch(e) { out.pagesErr = String(e.message||e); }
try {
  const nl = await eda.sch_Netlist.getNetlist('Protel2');
  out.protelLen = typeof nl === 'string' ? nl.length : -1;
  out.protelSample = typeof nl === 'string' ? nl.slice(0, 700) : '';
} catch(e) { out.protelErr = String(e.message||e); }
return out;
