let out = {};
try { out.srcProject = Object.keys(eda.dmt_SourceProject); } catch(e){ out.e1=String(e.message||e); }
try { out.dmtSchematic = Object.keys(eda.dmt_Schematic); } catch(e){ out.e2=String(e.message||e); }
try { out.srcSchematic = Object.keys(eda.dmt_SourceSchematic); } catch(e){ out.e3=String(e.message||e); }
return out;
