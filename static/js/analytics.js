/* Local, session-scoped analytical workbench. Source files are never uploaded here. */
(function (global) {
    'use strict';
    const numeric = v => typeof v === 'number' ? Number.isFinite(v) :
        typeof v === 'string' && v.trim() !== '' && Number.isFinite(Number(v));
    const escape = v => String(v ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;').replaceAll('"', '&quot;');
    const fmt = n => Number.isFinite(n) ? Number(n.toPrecision(6)).toLocaleString('en-US', {maximumSignificantDigits:6}) : '—';
    const check = (ok, message) => { if (!ok) throw new Error(message); };
    const limits = rows => check(rows.length <= 100000, 'Limit of 100,000 rows exceeded.');
    function delimited(text, delimiter) {
        const records = [];
        let quoted = false, field = '', row = [];
        for (let i = 0; i <= text.length; i++) {
            const c = text[i] ?? '\n';
            if (c === '"') {
                if (quoted && text[i+1] === '"') { field += '"'; i++; }
                else quoted = !quoted;
            } else if (!quoted && (c === delimiter || c === '\n')) {
                row.push(field.trim());
                field = '';
                if (c === '\n') {
                    if (row.some(Boolean)) records.push(row);
                    row = [];
                }
            } else field += c;
        }
        check(!quoted && records.length > 1, 'Expected a header and data rows with balanced quotes.');
        const keys = records.shift();
        check(keys.length<=256,'Limit of 256 columns exceeded.');
        check(keys.every(Boolean) && new Set(keys).size === keys.length, 'Use distinct, nonempty column names.');
        limits(records);
        return records.map((values, i) => {
            check(values.length === keys.length, `Wrong field count in record ${i+1}.`);
            return Object.fromEntries(keys.map((k,j) => [k,values[j]]));
        });
    }

    function sequences(text) {
        return text.trim().split(/^>/m).filter(Boolean).map(block => {
            const [name, ...lines] = block.split('\n');
            const seq = lines.join('').replace(/\s/g,'').toUpperCase();
            check(name.trim() && /^[A-Z*.-]+$/.test(seq), 'Expected FASTA headers and sequence letters.');
            return {name:name.trim(), seq, dna:/^[ACGTUN.-]+$/.test(seq)};
        });
    }
    function segments(records, width, step, mode) {
        const rows = [];
        let total=0;
        for (const {name,seq,dna} of records) {
            const nucleotide = mode === 'Nucleotide' || (mode === 'Auto' && dna);
            for (let i=0; i<seq.length; i+=step) {
                const part = seq.slice(i,i+width);
                total+=part.length;
                check(total<=25000000,'Too many overlapping windows. Increase the step.');
                const count = re => (part.match(re)||[]).length;
                rows.push({Record:name, Start:i+1, End:i+part.length, Length:part.length,
                    'GC %':nucleotide ? 100*count(/[GC]/g)/part.length : null,
                    'Hydrophobic %':nucleotide ? null : 100*count(/[AVILMFWY]/g)/part.length,
                    Gaps:count(/[.-]/g), Sequence:part});
                limits(rows);
                if (i+width >= seq.length) break;
            }
        }
        return rows;
    }
    function molecular(text, name, views) {
        const format = views.inferMolVisFormat(text, name);
        const tables = {};
        const atoms = [];
        if (format === 'sdf' || format === 'mol2') {
            const records = format === 'sdf' ? text.split(/^\$\$\$\$[ \t]*\n?/m) : text.split(/(?=^@<TRIPOS>MOLECULE)/m);
            const molecules = [];
            for (const record of records.filter(r=>r.trim())) {
                const lines = record.split('\n');
                const tag = {chain:'', resi:molecules.length+1, resName:lines[format==='sdf'?0:1]?.trim() || 'Untitled'};
                const before = atoms.length;
                if (format === 'sdf') {
                    check(!lines[3]?.includes('V3000'), 'Only V2000 SDF and MOL records are supported.');
                    views._parseSdfAtoms(record,atoms,tag);
                    check(atoms.length-before === parseInt(lines[3]?.slice(0,3),10), 'Incomplete V2000 atom block.');
                } else views._parseMol2Atoms(record,atoms,tag);
                check(atoms.length>before, 'No atoms in molecule '+tag.resi);
                const entry = {Record:tag.resi, Molecule:tag.resName, Atoms:atoms.length-before};
                if (format==='sdf') lines.forEach((s,i)=>{
                    const field = s.match(/^>\s*<([^>]+)>/);
                    if (field) entry['SD '+field[1]] = lines[i+1] || '';
                });
                molecules.push(entry);
            }
            if (molecules.length>1 || Object.keys(molecules[0]||{}).length>3) tables.Molecules = molecules;
        } else {
            const stats = views.analyzeMolVisPDB(text);
            const details = stats.residueDetails || [];
            if (details.length) {
                tables.Residues = details.map(r=>({Chain:r.chain, Position:r.num, Residue:r.name,
                    Atoms:r.atoms.length, 'B factor':r.bCount?r.rawB:null, Hydropathy:r.isProtein?r.hydropathy:null,
                    X:r.center.x,Y:r.center.y,Z:r.center.z}));
                const angles = views._computeRamachandranData(details);
                if (angles.length) tables.Ramachandran = angles.map(a=>({Phi:a.phi,Psi:a.psi,Chain:a.chain,Position:a.num,Residue:a.name}));
            }
            if (format==='cif') views._parseCifAtoms(text,atoms);
            else views._parsePdbAtoms(text,atoms);
        }
        if (atoms.length) tables.Atoms = atoms;
        check(Object.keys(tables).length, 'No supported molecular coordinates found.');
        return tables;
    }

    // Four-connected components of a luminance threshold, measured in source pixels.
    function components(gray, width, threshold, dark, minimum) {
        const labels = new Int32Array(gray.length);
        const queue = new Int32Array(gray.length);
        const rows = [];
        for (let i=0;i<gray.length;i++)
            if (gray[i]>=0 && (dark ? gray[i]<=threshold : gray[i]>=threshold)) labels[i]=-1;
        for (let i=0;i<gray.length;i++) {
            if (labels[i]!==-1) continue;
            const id = rows.length+1;
            let size=0, sum=0, sx=0, sy=0;
            function add(p) {
                if (labels[p]===-1) {labels[p]=id;queue[size++]=p;}
            }
            add(i);
            for (let j=0;j<size;j++) {
                const p=queue[j], x=p%width;
                sum+=gray[p]; sx+=x; sy+=Math.floor(p/width);
                if (x) add(p-1);
                if (x+1<width) add(p+1);
                add(p-width); add(p+width);
            }
            if (size<minimum) {
                for (let j=0;j<size;j++) labels[queue[j]]=0;
            } else {
                rows.push({Region:id,Area:size,Mean:sum/size,X:sx/size,Y:sy/size});
                limits(rows);
            }
        }
        return {labels,rows};
    }
    function summarize(values) {
        let mean=0, m2=0, n=0, min=Infinity, max=-Infinity;
        for (const v of values) {
            const delta=v-mean;
            mean+=delta/++n;
            m2+=delta*(v-mean);
            min=Math.min(min,v); max=Math.max(max,v);
        }
        return {n,mean:n?mean:null,sd:n>1?Math.sqrt(m2/(n-1)):null,min:n?min:null,max:n?max:null};
    }
    if (typeof module !== 'undefined' && module.exports) {
        module.exports={delimited,sequences,segments,components,summarize,molecular};
        return;
    }
    const files=[];
    let active,root,chart,filtered=[], page=0, selected=null;
    const find = id=>root.querySelector('#ana-'+id);
    const button = (id,label)=>`<button type="button" id="ana-${id}">${label}</button>`;
    const options = (values,current)=>values.map(v=>`<option ${v===current?'selected':''}>${escape(v)}</option>`).join('');
    const select = (id,label,values,current)=>`<label>${label}<select id="ana-${id}">${options(values,current)}</select></label>`;
    const number = (id,label,v,max)=>`<label>${label}<input type="number" id="ana-${id}" min="1" max="${max}" value="${v}"></label>`;
    function save(blob,name) {
        const a=document.createElement('a');
        a.href=URL.createObjectURL(blob);
        a.download=name;
        a.click();
        setTimeout(()=>URL.revokeObjectURL(a.href),10000);
    }
    function error(message='') {
        if (root) find('error').textContent=message;
    }
    function configure(d,table) {
        const rows=d.tables[table];
        limits(rows);
        const keys=new Set();
        for (const row of rows) {
            Object.keys(row).forEach(k=>keys.add(k));
            check(keys.size<=256, 'Limit of 256 columns exceeded.');
        }
        const columns=[...keys];
        const numbers=columns.filter(k=>rows.some(r=>Object.hasOwn(r,k)&&numeric(r[k])));
        const x=numbers[0];
        let y=numbers[1]||x;
        if(table==='Segments') y=numbers.includes('GC %')?'GC %':'Hydrophobic %';
        if(table==='Residues' && numbers.includes('B factor')) y='B factor';
        Object.assign(d,{table,rows,columns,numbers,x,y,type:table==='Ramachandran'?'Scatter':'Line',query:'',sort:null,
            zoom:null,zoomMode:'box',imgZoom:{scale:1,x:0,y:0},sheetZoom:1});
    }
    function add(d) {
        Object.values(d.tables).forEach(limits);
        configure(d,Object.keys(d.tables)[0]);
        files.push(d);
        active=d;
        if (root) render();
    }
    function imageData(canvas) {
        const {width:w,height:h}=canvas;
        const pixels=canvas.getContext('2d').getImageData(0,0,w,h);
        const gray=new Int16Array(w*h), hist=new Uint32Array(256);
        for(let i=0;i<gray.length;i++) {
            const j=i*4, a=pixels.data;
            gray[i]=a[j+3] ? Math.round(.2126*a[j]+.7152*a[j+1]+.0722*a[j+2]) : -1;
            if(gray[i]>=0) hist[gray[i]]++;
        }
        const d={pixels,gray,threshold:128,dark:false,minimum:4,tables:{
            Histogram:Array.from(hist,(Pixels,Intensity)=>({Intensity,Pixels}))
        }};
        segmentImage(d);
        return d;
    }
    function segmentImage(d) {
        const result=components(d.gray,d.pixels.width,d.threshold,d.dark,d.minimum);
        d.labels=result.labels;
        d.tables.Regions=result.rows;
    }
    async function read(file) {
        check(file.size<=20*1024*1024,'Maximum file size is 20 MiB.');
        const name=file.name;
        if (/^image\//.test(file.type)||/\.(png|jpe?g|bmp|webp|gif|avif)$/i.test(name)) {
            const bitmap=await createImageBitmap(file);
            try {
                check(bitmap.width*bitmap.height<=8000000,'Maximum image size is 8 megapixels.');
                const canvas=document.createElement('canvas');
                canvas.width=bitmap.width;canvas.height=bitmap.height;
                canvas.getContext('2d').drawImage(bitmap,0,0);
                return {name,...imageData(canvas)};
            } finally {bitmap.close();}
        }
        const text=(await file.text()).replace(/\r\n?/g,'\n').trimEnd();
        if (/\.(csv|tsv)$/i.test(name)) return {name,tables:{Data:delimited(text,/\.tsv$/i.test(name)?'\t':',')}};
        if (/^\s*>/.test(text)) {
            const records=sequences(text);
            return {name,records,width:50,step:50,mode:'Auto',tables:{Segments:segments(records,50,50,'Auto')}};
        }
        check(/\.(pdb|ent|cif|mmcif|sdf|mol2?)$/i.test(name),'Unsupported format. Use a table, image, FASTA or molecular file.');
        return {name,text,tables:molecular(text,name,global.Views)};
    }
    async function importFiles(list) {
        const failures=[];
        for (const f of list) {
            try {add(await read(f));}
            catch(e) {failures.push(f.name+' — '+e.message);}
        }
        error(failures.join(' · '));
    }


    function mask(binary=false) {
        const d=active,{width,height}=d.pixels;
        const canvas=binary?document.createElement('canvas'):find('image');
        canvas.width=width;canvas.height=height;
        const ctx=canvas.getContext('2d'), frame=ctx.createImageData(width,height);
        frame.data.set(d.pixels.data);
        const focus=d.table==='Regions'?selected?.Region:0;
        for(let i=0;i<d.labels.length;i++) {
            const id=d.labels[i], j=i*4;
            if(binary) {
                frame.data.fill(id?255:0,j,j+3);
                frame.data[j+3]=255;
            } else if(id && find('overlay').checked) {
                const tint=id===focus?[255,177,49]:[15,219,179];
                for(let k=0;k<3;k++) frame.data[j+k]=.35*frame.data[j+k]+.65*tint[k];
            }
        }
        ctx.putImageData(frame,0,0);
        return canvas;
    }
    function tools(d) {
        if(d.records) return `<div class="an-controls">
            ${select('mode','Alphabet',['Auto','Nucleotide','Protein'],d.mode)}
            ${number('width','Window',d.width,10000)}${number('step','Step',d.step,10000)}
            ${button('apply','Segment')}<small>1-based, inclusive · Percentages use full window length · Hydrophobic residues AVILMFWY</small></div>`;
        if(!d.gray) return '';
        return `<div class="an-controls">
            ${select('polarity','Foreground',['Bright','Dark'],d.dark?'Dark':'Bright')}
            <label>Intensity <output id="ana-value">${d.threshold}</output><input id="ana-cut" type="range" min="0" max="255" value="${d.threshold}"></label>
            ${number('minimum','Min area (px)',d.minimum,d.gray.length)}
            ${button('apply','Segment')}${button('mask','Mask PNG')}
            <label><input id="ana-overlay" type="checkbox" checked> Overlay</label>
            <small>${d.pixels.width} × ${d.pixels.height} px · ${d.tables.Regions.length} regions · 4-connected</small></div>`;
    }
    const sheet = global.PhonosWorksheet;
    function openSheet(source) {
        try {
            const book=source ? sheet.create(source.columns,filtered) : sheet.create();
            const d={name:source ? source.name+' · '+source.table+' copy' : 'Sheet '+(files.length+1),
                book, editing:true, tables:{}, pid:source?.pid, links:source?.links,
                source:source ? source.name+' · '+source.table : null, provenance:source ? parameters(source) : ''};
            recalculate(d);
            add(d);
        } catch(e) { error(e.message); }
    }

    function parameters(d) {
        const notes=[];
        if (d.provenance) notes.push(d.provenance);
        if (d.records) notes.push(`Alphabet ${d.mode} · Window ${d.width} · Step ${d.step}`);
        if (d.gray) notes.push(`${d.dark?'Dark':'Bright'} threshold ${d.threshold} · Minimum area ${d.minimum} px`);
        if (!d.book && d.query) notes.push('Filter · '+d.query);
        if (!d.book && d.sort) notes.push('Order · '+d.sort+(d.direction===1?' ascending':' descending'));
        return notes.join('\n').slice(0,6000);
    }

    function saveSnapshot(d) {
        try {
            const book=d.book || sheet.create(d.columns,filtered);
            check(d.book || filtered.length,'No filtered rows to save.');
            global.PhonosResearch.saveSnapshot({
                pid:d.pid, links:d.links||[], title:d.name,
                source:d.source || d.name+' · '+d.table, notes:parameters(d),
                worksheet:{columns:book.columns,raw:d.book ? book.raw : book.raw.slice(0,filtered.length)},
                message:d.book ? 'Save the entire worksheet with its formulas.' :
                    'Save the filtered table as a worksheet. Original media and chart settings stay local.'
            });
        } catch(e) {error(e.message);}
    }

    function recalculate(d) {
        const {book}=d;
        book.values=sheet.calculate(book.raw);
        book.keys=book.raw[0].map((_,i)=>sheet.column(i)+(book.columns[i]?' · '+book.columns[i]:''));
        // Keep blank grid padding out of analysis, missing-value counts and exports.
        const used=book.keys.map((_,c)=>book.columns[c] || book.raw.some(row=>row[c] !== ''));
        d.tables.Worksheet=book.values.flatMap((row,r)=>book.raw[r].every(v=>v==='') ? [] :
            [Object.fromEntries(book.keys.flatMap((k,c)=>used[c]?[[k,row[c]]]:[]))]);
        const {x,y,type,zoom,zoomMode,sheetZoom}=d;
        configure(d,'Worksheet');
        if (d.numbers.includes(x)) d.x=x;
        if (d.numbers.includes(y) && x!==y) d.y=y;
        if (type) d.type=type;
        if (zoom) d.zoom=zoom;
        if (zoomMode) d.zoomMode=zoomMode;
        if (sheetZoom) d.sheetZoom=sheetZoom;
    }

    function editor(d) {
        const b=d.book;
        d.sheetZoom=d.sheetZoom||1;
        find('editor').innerHTML=`<div class="an-controls">
            ${button('undo','Undo') }${button('redo','Redo') }${button('more','+ 10 rows') }${button('col','+ Column')}
            <div class="an-zoom-toolbar-group" style="margin-left:auto">
                ${button('sheet-zout','−')}<span class="an-zoom-badge" id="ana-sheet-zval">${Math.round(d.sheetZoom*100)}%</span>${button('sheet-zin','+')}
                ${button('sheet-expand','⤢ Frame Zoom')}
            </div>
            <small>Paste a block from Excel or enter a formula like =AVERAGE(A1:A10)</small></div>
            <div class="an-formula"><strong id="ana-ref"></strong><i>ƒx</i>
                <input id="ana-formula" aria-label="Formula or value" autocomplete="off" spellcheck="false">
                ${button('enter','Apply')}</div>
            <div id="ana-cells" class="an-cells-zoomable" style="--sheet-scale:${d.sheetZoom}"></div>
            <div class="an-actions an-status">${button('values','Export CSV')}${button('back','←') }<span id="ana-position"></span>${button('forward','→')}
                <small id="ana-summary"></small></div>
            <details><summary>Formula reference</summary>
            <p>Use +, -, *, / and parentheses. SUM, COUNT, AVERAGE, MEDIAN, MIN, MAX, STDEV.S and VAR.S accept numbers, cells and rectangular ranges. For example, =SUM(A1:B4)/2. Start a value with an apostrophe to keep it as text.</p>
            <p>Press Enter to save, Tab to move right or Esc to cancel. Export CSV saves calculated values. Reloading clears all edits.</p></details>`;
        find('values').onclick=()=>exportTable(d.columns,d.rows,d.name+'.csv');
        const cells=find('cells'), formula=find('formula');
        const setSheetZoom=next=>{
            d.sheetZoom=Math.round(Math.max(0.8,Math.min(1.4,next))*100)/100;
            cells.style.setProperty('--sheet-scale',d.sheetZoom);
            find('sheet-zval').textContent=Math.round(d.sheetZoom*100)+'%';
        };
        find('sheet-zout').onclick=()=>setSheetZoom(d.sheetZoom-0.1);
        find('sheet-zin').onclick=()=>setSheetZoom(d.sheetZoom+0.1);
        find('sheet-expand').onclick=()=>global.PhonosDynamicUI?.openFrameZoom(find('editor'),d.name+' · Worksheet');
        const pageSize=30;
        function focus(r,c,move=false) {
            b.r=r; b.c=c;
            const key=sheet.column(c)+(r+1);
            find('values').disabled=!d.rows.length;
            find('ref').textContent=key;
            formula.value=b.raw[r][c];
            cells.querySelector('[aria-selected=true]')?.removeAttribute('aria-selected');
            const el=cells.querySelector(`[data-cell="${key}"]`);
            el.setAttribute('aria-selected','true');
            if (move) {el.focus(); el.select();}
            const stats=sheet.statistics(b.values.map(row=>row[c]).filter(v=>typeof v==='number'));
            find('summary').textContent=`Column ${sheet.column(c)}   ·   Count ${stats.Count}   ·   Sum ${fmt(stats.Sum)}   ·   Mean ${fmt(stats.Mean)}   ·   Median ${fmt(stats.Median)}`;
        }
        function change(action,rebuild=false) {
            try {
                error();
                action();
                recalculate(d);
                if (rebuild) draw();
                else {
                    cells.querySelectorAll('input').forEach(el=>{
                        el.value=b.values[el.dataset.r][el.dataset.c];
                    });
                    focus(b.r,b.c);
                }
                find('undo').disabled=!b.undo.length;
                find('redo').disabled=!b.redo.length;
            } catch(e) {error(e.message);}
        }
        function commit(value) {
            if (value!==b.raw[b.r][b.c]) change(()=>sheet.edit(b,[[value]]));
        }
        function move(dr,dc) {
            const r=Math.max(0,Math.min(b.r+dr,b.raw.length-1));
            const c=Math.max(0,Math.min(b.c+dc,b.keys.length-1));
            if (Math.floor(r/pageSize)!==Math.floor(b.r/pageSize)) {b.r=r;draw();}
            focus(r,c,true);
        }
        function draw() {
            const start=Math.floor(b.r/pageSize)*pageSize;
            const rows=b.values.slice(start,start+pageSize);
            cells.innerHTML=`<table><thead><tr><th></th>${b.keys.map(k=>`<th>${escape(k)}</th>`).join('')}</tr></thead>
                <tbody>${rows.map((row,i)=>`<tr><th>${start+i+1}</th>${row.map((v,c)=>{
                    const key=sheet.column(c)+(start+i+1);
                    return `<td><input aria-label="${key}" data-cell="${key}" data-r="${start+i}" data-c="${c}" spellcheck="false" autocomplete="off" value="${escape(v)}"></td>`;
                }).join('')}</tr>`).join('')}</tbody></table>`;
            find('position').textContent=`${start+1}–${start+rows.length} of ${b.raw.length}`;
            find('back').disabled=!start;
            find('forward').disabled=start+rows.length>=b.raw.length;
            find('undo').disabled=!b.undo.length;
            find('redo').disabled=!b.redo.length;
            focus(b.r,b.c);
        }
        cells.addEventListener('focusin',e=>{
            const el=e.target;
            focus(+el.dataset.r,+el.dataset.c);
            el.value=formula.value;
            el.select();
        });
        cells.oninput=e=>{formula.value=e.target.value;};
        cells.addEventListener('focusout',e=>{
            commit(e.target.value);
            e.target.value=b.values[b.r][b.c];
        });
        cells.onkeydown=e=>{
            if (e.key==='Escape') {
                e.target.value=b.raw[b.r][b.c];
                e.target.blur();
            } else if (['Tab','Enter','ArrowDown','ArrowUp'].includes(e.key)) {
                if (e.key==='Tab' && (e.shiftKey ? b.c===0 : b.c===b.keys.length-1)) return;
                e.preventDefault();
                e.target.blur();
                const direction=e.shiftKey || e.key==='ArrowUp' ? -1 : 1;
                if(e.key==='Tab') move(0,direction);
                else move(direction,0);
            }
        };
        cells.onpaste=e=>{
            const text=e.clipboardData.getData('text/plain').replace(/\r\n?/g,'\n').replace(/\n$/,'');
            if (!/[\t\n]/.test(text)) return;
            e.preventDefault();
            if (text.length>2000000) return error('Paste up to 2 million characters at once.');
            const block=text.split('\n').map(line=>line.split('\t'));
            e.target.blur();
            change(()=>sheet.edit(b,block),true);
        };
        formula.onkeydown=e=>{
            if (e.key==='Enter') {commit(formula.value);focus(b.r,b.c,true);}
            if (e.key==='Escape') formula.value=b.raw[b.r][b.c];
        };
        formula.onchange=()=>commit(formula.value);
        find('enter').onclick=()=>commit(formula.value);
        for (const dir of ['undo','redo']) find(dir).onclick=()=>change(()=>sheet.history(b,dir),true);
        find('more').onclick=()=>change(()=>sheet.edit(b,[['']],b.raw.length+9,0),true);
        find('col').onclick=()=>change(()=>sheet.edit(b,[['']],0,b.keys.length),true);
        find('back').onclick=()=>move(-pageSize,0);
        find('forward').onclick=()=>move(Math.min(pageSize,b.raw.length-1-b.r),0);
        draw();
    }

    function exportTable(columns,rows,name) {
        const quote=v=>{
            let s=String(v??'');
            if(!numeric(v) && /^\s*[=+@-]/.test(s)) s="'"+s;
            return '"'+s.replaceAll('"','""')+'"';
        };
        const lines=[columns.map(quote).join(',')];
        for(const row of rows) lines.push(columns.map(k=>quote(Object.hasOwn(row,k)?row[k]:null)).join(','));
        save(new Blob([lines.join('\r\n')],{type:'text/csv;charset=utf-8'}),name);
    }

    function showStatistics() {
        const d=active;
        const rows=d.numbers.map(k=>{
            const values=filtered.filter(r=>numeric(r[k])).map(r=>Number(r[k]));
            return {Column:k,...sheet.statistics(values),'Excluded':filtered.length-values.length};
        });
        const pairs=filtered.filter(r=>numeric(r[d.x]) && numeric(r[d.y])).map(r=>[Number(r[d.x]),Number(r[d.y])]);
        const metrics=sheet.regression(pairs);
        find('results').innerHTML=rows.length ? `<div class="an-results"><table><thead><tr>
            ${Object.keys(rows[0]).map(k=>`<th>${k}</th>`).join('')}</tr></thead>
            <tbody>${rows.map(row=>`<tr>${Object.values(row).map((v,i)=>`<td>${i?fmt(v):escape(v)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>
            <div class="an-actions"><small>Quartiles use inclusive interpolation. Excluded counts include blanks and nonnumeric values.</small>
            ${button('summary-csv','Statistics CSV')}</div>
            ${d.x===d.y?'':`<h4>Linear fit · ${escape(d.y)} against ${escape(d.x)}</h4><div class="an-fit">
                ${Object.entries(metrics).map(([k,v])=>`<span>${k} <strong>${fmt(v)}</strong></span>`).join('')}</div>`}` :
            '<small>Enter numeric data to see statistics.</small>';
        if(rows.length) find('summary-csv').onclick=()=>{
            const output=rows.slice();
            const keys=Object.keys(rows[0]);
            if(d.x!==d.y) {
                keys.push('X','Y',...Object.keys(metrics));
                output.push({Column:'Linear fit',X:d.x,Y:d.y,...metrics});
            }
            exportTable(keys,output,d.name+'.statistics.csv');
        };
    }

    // Chart extent & zoom helpers
    let fullExtent=null;
    let suppressNextChartClick=false;

    function updatePlotZoomUI(d) {
        const badge=find('zoom-badge');
        const resetBtn=find('zoom-reset');
        const plotBox=find('plot-box');
        const boxBtn=find('mode-box');
        const panBtn=find('mode-pan');
        if (boxBtn) boxBtn.setAttribute('aria-pressed', String(d.zoomMode!=='pan'));
        if (panBtn) panBtn.setAttribute('aria-pressed', String(d.zoomMode==='pan'));
        if (plotBox) {
            plotBox.classList.toggle('is-box-mode', d.zoomMode!=='pan');
            plotBox.classList.toggle('is-pan-mode', d.zoomMode==='pan');
        }
        if (!badge || !resetBtn) return;
        if (!d.zoom || !fullExtent) {
            badge.textContent='1.0×';
            resetBtn.disabled=true;
            return;
        }
        const fx=fullExtent.xMax-fullExtent.xMin;
        const zx=(d.zoom.xMax??fullExtent.xMax)-(d.zoom.xMin??fullExtent.xMin);
        const factor=(fx>0 && zx>0) ? Math.max(1, fx/zx) : 1;
        badge.textContent=factor.toFixed(1)+'×';
        resetBtn.disabled=false;
    }

    function zoomPlotByFactor(d, factor, anchorXRatio=0.5, anchorYRatio=0.5) {
        if (!fullExtent) return;
        const bar=d.type==='Bar'||d.type==='Histogram';
        const curXMin=d.zoom?.xMin ?? fullExtent.xMin;
        const curXMax=d.zoom?.xMax ?? fullExtent.xMax;
        const curYMin=d.zoom?.yMin ?? fullExtent.yMin;
        const curYMax=d.zoom?.yMax ?? fullExtent.yMax;
        const fullXSpan=Math.max(1e-9, fullExtent.xMax-fullExtent.xMin);
        const fullYSpan=Math.max(1e-9, fullExtent.yMax-fullExtent.yMin);

        const nextXSpan=Math.min(fullXSpan, Math.max(fullXSpan/80, (curXMax-curXMin)*factor));
        const anchorX=curXMin+(curXMax-curXMin)*anchorXRatio;
        let xMin=anchorX-nextXSpan*anchorXRatio;
        let xMax=xMin+nextXSpan;
        if (xMin<fullExtent.xMin) { xMin=fullExtent.xMin; xMax=Math.min(fullExtent.xMax, xMin+nextXSpan); }
        if (xMax>fullExtent.xMax) { xMax=fullExtent.xMax; xMin=Math.max(fullExtent.xMin, xMax-nextXSpan); }

        if (bar) {
            const minIdx=Math.max(0, Math.floor(xMin));
            const maxIdx=Math.min(fullExtent.xMax, Math.ceil(xMax));
            if (minIdx<=0 && maxIdx>=fullExtent.xMax) d.zoom=null;
            else if (maxIdx>minIdx) d.zoom={xMin:minIdx,xMax:maxIdx};
        } else {
            const nextYSpan=Math.min(fullYSpan, Math.max(fullYSpan/80, (curYMax-curYMin)*factor));
            const anchorY=curYMin+(curYMax-curYMin)*anchorYRatio;
            let yMin=anchorY-nextYSpan*anchorYRatio;
            let yMax=yMin+nextYSpan;
            if (yMin<fullExtent.yMin) { yMin=fullExtent.yMin; yMax=Math.min(fullExtent.yMax, yMin+nextYSpan); }
            if (yMax>fullExtent.yMax) { yMax=fullExtent.yMax; yMin=Math.max(fullExtent.yMin, yMax-nextYSpan); }
            if (nextXSpan>=fullXSpan*0.995 && nextYSpan>=fullYSpan*0.995) d.zoom=null;
            else d.zoom={xMin,xMax,yMin,yMax};
        }
        plot();
    }

    function bindPlotInteractions(d) {
        const box=find('plot-box');
        const marquee=find('zoom-box');
        const marqueeHud=find('zoom-box-hud');
        if (!box || box.dataset.zoomBound==='1') return;
        box.dataset.zoomBound='1';

        let dragging=false, mode='box', startX=0, startY=0, startZoom=null;

        const clampToArea=(px, py, area)=>({
            x:Math.max(area.left, Math.min(area.right, px)),
            y:Math.max(area.top, Math.min(area.bottom, py))
        });

        box.addEventListener('pointerdown', e=>{
            if (e.button!==0 || !chart || !fullExtent) return;
            const rect=box.getBoundingClientRect();
            const px=e.clientX-rect.left, py=e.clientY-rect.top;
            const area=chart.chartArea;
            if (!area || px<area.left || px>area.right || py<area.top || py>area.bottom) return;
            dragging=true;
            mode=(e.shiftKey || d.zoomMode==='pan') ? 'pan' : 'box';
            startX=px; startY=py;
            startZoom=d.zoom ? {...d.zoom} : {...fullExtent};
            box.setPointerCapture?.(e.pointerId);
            if (mode==='pan') box.classList.add('is-panning');
        });

        box.addEventListener('pointermove', e=>{
            if (!dragging || !chart || !fullExtent) return;
            const rect=box.getBoundingClientRect();
            const area=chart.chartArea;
            if (!area) return;
            const cur=clampToArea(e.clientX-rect.left, e.clientY-rect.top, area);
            const dx=cur.x-startX, dy=cur.y-startY;
            if (Math.hypot(dx, dy)<5) return;

            if (mode==='box') {
                const left=Math.min(startX, cur.x), top=Math.min(startY, cur.y);
                const w=Math.abs(cur.x-startX), h=Math.abs(cur.y-startY);
                const bar=d.type==='Bar'||d.type==='Histogram';
                marquee.style.display='block';
                marquee.style.left=left+'px';
                marquee.style.top=(bar?area.top:top)+'px';
                marquee.style.width=w+'px';
                marquee.style.height=(bar?(area.bottom-area.top):h)+'px';
                const xScale=chart.scales.x;
                if (xScale) {
                    const v0=xScale.getValueForPixel(left), v1=xScale.getValueForPixel(left+w);
                    marqueeHud.textContent=`${fmt(Math.min(v0,v1))} → ${fmt(Math.max(v0,v1))}`;
                }
            } else if (d.zoom) {
                const areaW=Math.max(1, area.right-area.left);
                const areaH=Math.max(1, area.bottom-area.top);
                const spanX=startZoom.xMax-startZoom.xMin;
                const shiftX=-(dx/areaW)*spanX;
                let xMin=startZoom.xMin+shiftX, xMax=startZoom.xMax+shiftX;
                if (xMin<fullExtent.xMin) { xMax+=fullExtent.xMin-xMin; xMin=fullExtent.xMin; }
                if (xMax>fullExtent.xMax) { xMin-=xMax-fullExtent.xMax; xMax=fullExtent.xMax; }
                const bar=d.type==='Bar'||d.type==='Histogram';
                if (bar) {
                    d.zoom={xMin:Math.max(0,Math.round(xMin)),xMax:Math.min(fullExtent.xMax,Math.round(xMax))};
                } else {
                    const spanY=startZoom.yMax-startZoom.yMin;
                    const shiftY=(dy/areaH)*spanY;
                    let yMin=startZoom.yMin+shiftY, yMax=startZoom.yMax+shiftY;
                    if (yMin<fullExtent.yMin) { yMax+=fullExtent.yMin-yMin; yMin=fullExtent.yMin; }
                    if (yMax>fullExtent.yMax) { yMin-=yMax-fullExtent.yMax; yMax=fullExtent.yMax; }
                    d.zoom={xMin,xMax,yMin,yMax};
                }
                plot();
            }
        });

        const finishDrag=e=>{
            if (!dragging) return;
            dragging=false;
            box.classList.remove('is-panning');
            marquee.style.display='none';
            if (!chart || !fullExtent) return;
            const rect=box.getBoundingClientRect();
            const area=chart.chartArea;
            if (!area) return;
            const end=clampToArea(e.clientX-rect.left, e.clientY-rect.top, area);
            const dist=Math.hypot(end.x-startX, end.y-startY);
            if (dist<6) return;
            suppressNextChartClick=true;
            setTimeout(()=>{suppressNextChartClick=false;}, 80);

            if (mode==='box') {
                const xScale=chart.scales.x, yScale=chart.scales.y;
                if (!xScale || !yScale) return;
                const x0=xScale.getValueForPixel(Math.min(startX,end.x));
                const x1=xScale.getValueForPixel(Math.max(startX,end.x));
                const bar=d.type==='Bar'||d.type==='Histogram';
                if (bar) {
                    const minIdx=Math.max(0, Math.floor(Math.min(x0,x1)));
                    const maxIdx=Math.min(fullExtent.xMax, Math.ceil(Math.max(x0,x1)));
                    if (maxIdx>minIdx) { d.zoom={xMin:minIdx,xMax:maxIdx}; plot(); }
                } else {
                    const y0=yScale.getValueForPixel(Math.max(startY,end.y));
                    const y1=yScale.getValueForPixel(Math.min(startY,end.y));
                    const nextXMin=Math.min(x0,x1), nextXMax=Math.max(x0,x1);
                    const nextYMin=Math.min(y0,y1), nextYMax=Math.max(y0,y1);
                    if (Number.isFinite(nextXMin) && Number.isFinite(nextXMax) && nextXMax>nextXMin &&
                        Number.isFinite(nextYMin) && Number.isFinite(nextYMax) && nextYMax>nextYMin) {
                        d.zoom={xMin:nextXMin,xMax:nextXMax,yMin:nextYMin,yMax:nextYMax};
                        plot();
                    }
                }
            }
        };

        box.addEventListener('pointerup', finishDrag);
        box.addEventListener('pointercancel', finishDrag);
        box.addEventListener('dblclick', ()=>{ if (d.zoom) { d.zoom=null; plot(); } });

        // Wheel zoom around pointer position
        box.addEventListener('wheel', e=>{
            if (!chart || !fullExtent) return;
            const rect=box.getBoundingClientRect();
            const area=chart.chartArea;
            if (!area) return;
            const px=e.clientX-rect.left, py=e.clientY-rect.top;
            if (px<area.left || px>area.right || py<area.top || py>area.bottom) return;
            e.preventDefault();
            const ax=Math.max(0, Math.min(1, (px-area.left)/Math.max(1, area.right-area.left)));
            const ay=Math.max(0, Math.min(1, 1-(py-area.top)/Math.max(1, area.bottom-area.top)));
            zoomPlotByFactor(d, e.deltaY<0 ? 0.78 : 1.28, ax, ay);
        }, {passive:false});
    }

    function bindImageFrame(d) {
        const frame=find('image-frame');
        const canvas=find('image');
        const readout=find('img-zval');
        if (!frame || !canvas) return;
        d.imgZoom=d.imgZoom||{scale:1,x:0,y:0};

        const apply=()=>{
            const z=d.imgZoom;
            if (z.scale<=1.01) { z.scale=1; z.x=0; z.y=0; }
            canvas.style.transform=`translate3d(${Math.round(z.x)}px, ${Math.round(z.y)}px, 0) scale(${z.scale})`;
            frame.classList.toggle('is-zoomed', z.scale>1.05);
            if (readout) readout.textContent=Math.round(z.scale*100)+'%';
        };
        apply();

        find('img-zin').onclick=()=>{ d.imgZoom.scale=Math.min(8, Math.round((d.imgZoom.scale*1.35)*100)/100); apply(); };
        find('img-zout').onclick=()=>{ d.imgZoom.scale=Math.max(1, Math.round((d.imgZoom.scale/1.35)*100)/100); apply(); };
        find('img-zreset').onclick=()=>{ d.imgZoom={scale:1,x:0,y:0}; apply(); };
        find('img-expand').onclick=()=>global.PhonosDynamicUI?.openFrameZoom(find('image-wrap'), d.name+' · Image');

        frame.addEventListener('wheel', e=>{
            e.preventDefault();
            const next=e.deltaY<0 ? d.imgZoom.scale*1.22 : d.imgZoom.scale/1.22;
            d.imgZoom.scale=Math.max(1, Math.min(8, Math.round(next*100)/100));
            apply();
        }, {passive:false});

        let panning=false, sx=0, sy=0, ox=0, oy=0, moved=false;
        frame.addEventListener('pointerdown', e=>{
            if (e.button!==0) return;
            panning=true; moved=false;
            sx=e.clientX; sy=e.clientY;
            ox=d.imgZoom.x; oy=d.imgZoom.y;
            frame.setPointerCapture?.(e.pointerId);
        });
        frame.addEventListener('pointermove', e=>{
            if (!panning) return;
            const dx=e.clientX-sx, dy=e.clientY-sy;
            if (Math.hypot(dx,dy)>4 && d.imgZoom.scale>1.01) {
                moved=true;
                frame.classList.add('is-panning');
                d.imgZoom.x=ox+dx;
                d.imgZoom.y=oy+dy;
                apply();
            }
        });
        const endPan=e=>{
            if (!panning) return;
            panning=false;
            frame.classList.remove('is-panning');
            if (moved) return;
            // Click-to-inspect accurately maps pointer through current visual transform
            const rect=canvas.getBoundingClientRect();
            if (e.clientX<rect.left || e.clientX>rect.right || e.clientY<rect.top || e.clientY>rect.bottom) return;
            const ix=Math.floor((e.clientX-rect.left)*canvas.width/rect.width);
            const iy=Math.floor((e.clientY-rect.top)*canvas.height/rect.height);
            const id=d.labels[iy*canvas.width+ix];
            if (!id) return;
            configure(d,'Regions');render();choose(d.rows[id-1]);
        };
        frame.addEventListener('pointerup', endPan);
        frame.addEventListener('pointercancel', ()=>{ panning=false; frame.classList.remove('is-panning'); });
        frame.addEventListener('dblclick', ()=>{ d.imgZoom={scale:1,x:0,y:0}; apply(); });
    }

    function render() {
        chart?.destroy();chart=null;
        page=0;selected=null;fullExtent=null;
        const d=active;
        root.innerHTML=`<header><div><h2>Analytics</h2><small>Unsaved changes clear on reload</small></div>
            <div class="an-actions">
            ${d?select('files','Dataset',files.map((f,i)=>`${i+1} · ${f.name}`),`${files.indexOf(d)+1} · ${d.name}`)+button('close','Close') : ''}
            ${d?button('save','Save to project'):''}${button('new','New sheet')}${button('open','Open files')}<input hidden multiple type="file" id="ana-input" accept="image/*,.csv,.tsv,.fa,.fasta,.faa,.fna,.pdb,.ent,.mmcif,.cif,.sdf,.mol,.mol2"></div></header>
            <div role="alert" id="ana-error"></div>
            ${!d?`<section class="an-empty">
                <svg width="86" height="58" viewBox="0 0 86 58" fill="none" stroke="currentColor" stroke-width="3"><path d="M3 2v52h81M10 40l19-20 15 11L67 8l13 6"/><path opacity=".4" d="M19 48V37m16 11V31m16 17V34m16 14V19"/></svg>
                <h3>Drop files to start exploring</h3>
                <p>Spreadsheets · CSV & TSV tables · Images · FASTA sequences<br>PDB, mmCIF, SDF, MOL & MOL2 structures</p>
                <div class="an-actions">${button('demo','Explore sample data')}${button('browse','Browse files')}</div>
                <small>20 MiB per file · 8 MP per image · 100,000 rows per table</small></section>`:
            `<div class="an-tools"><div class="an-actions">
                ${d.book ? `<button id="ana-edit" aria-pressed="${d.editing}">Worksheet</button><button id="ana-analyze" aria-pressed="${!d.editing}">Analysis</button>` :
                    button('copy','Copy to sheet')}
                ${d.book?'':Object.keys(d.tables).map((t,i)=>`<button data-index="${i}" aria-pressed="${t===d.table}">${t}</button>`).join('')}
                ${d.text?button('viewer','Open in 3D ↗'):''}</div>${tools(d)}</div>
            <div class="an-panel" id="ana-editor" ${d.editing?'':'hidden'}></div>
            <div id="ana-analysis" ${d.editing?'hidden':''}>
            <div class="an-panel" id="ana-plot-panel">
            <div class="an-controls">
                ${select('type','Plot',['Line','Scatter','Bar','Histogram'],d.type)}
                ${select('x','X',d.numbers,d.x)}${select('y','Y',d.numbers,d.y)}
                <label>Filter<input id="ana-query" type="search" placeholder="Search rows" value="${escape(d.query)}"></label>
                ${button('png','Plot PNG') }${button('csv','Export CSV')}</div>
            <div id="ana-metrics"></div>
            <div class="an-views">
                ${d.gray?`<div class="an-image-wrap" id="ana-image-wrap">
                    <div class="an-zoom-toolbar">
                        <div class="an-zoom-toolbar-group">
                            ${button('img-zout','−')}<span class="an-zoom-badge" id="ana-img-zval">100%</span>${button('img-zin','+')}${button('img-zreset','Fit')}
                        </div>
                        ${button('img-expand','⤢')}
                    </div>
                    <div class="an-image-frame" id="ana-image-frame" title="Scroll to zoom · Drag to pan · Click region to inspect">
                        <canvas id="ana-image"></canvas>
                    </div>
                </div>`:''}
                <div class="an-plot-wrap">
                    <div class="an-zoom-toolbar">
                        <div class="an-zoom-toolbar-group">
                            <button type="button" id="ana-mode-box" aria-pressed="${d.zoomMode!=='pan'}" title="Drag a box on the chart to zoom into that frame">Box Zoom</button>
                            <button type="button" id="ana-mode-pan" aria-pressed="${d.zoomMode==='pan'}" title="Drag to pan when zoomed (or hold Shift)">Pan</button>
                            ${button('zoom-out','−')}<span class="an-zoom-badge" id="ana-zoom-badge">1.0×</span>${button('zoom-in','+')}${button('zoom-reset','Reset')}
                        </div>
                        ${button('plot-expand','⤢ Frame Zoom')}
                    </div>
                    <div class="an-plot" id="ana-plot-box">
                        <canvas id="ana-chart"></canvas>
                        <div class="an-zoom-box" id="ana-zoom-box"><span class="an-zoom-box-hud" id="ana-zoom-box-hud"></span></div>
                    </div>
                </div>
            </div>
            <small id="ana-note"></small></div>
            <details class="an-panel" id="ana-stats"><summary>Descriptive statistics & linear regression</summary><div id="ana-results"></div></details>
            <div class="an-panel"><div class="an-actions"><strong id="ana-count"></strong>
                ${button('prev','← Previous')}${button('next','Next →')}</div>
                <div id="ana-grid"></div><pre id="ana-detail"></pre></div></div>`}`;
        find('new').onclick=()=>openSheet();
        find('open').onclick=()=>find('input').click();
        find('input').onchange=e=>importFiles([...e.target.files]);
        if(!d) {
            find('browse').onclick=find('open').onclick;
            find('demo').onclick=demo;
            return;
        }
        find('save').onclick=()=>saveSnapshot(d);
        find('files').onchange=e=>{active=files[e.target.selectedIndex];render();};
        find('close').onclick=()=>{
            files.splice(files.indexOf(d),1);
            active=files.at(-1);
            render();
        };
        if(d.book) {
            find('edit').onclick=()=>{d.editing=true;render();};
            find('analyze').onclick=()=>{d.editing=false;render();};
            if(d.editing) {editor(d);return;}
        } else find('copy').onclick=()=>openSheet(d);
        find('stats').ontoggle=()=>{if(root && active===d && find('stats')?.open) showStatistics();};
        root.querySelectorAll('[data-index]').forEach(b=>b.onclick=()=>{
            configure(d,Object.keys(d.tables)[b.dataset.index]);render();
        });
        if(d.text) find('viewer').onclick=()=>{
            global.App._pendingMolVisTarget={type:'analytics',id:'local',text:d.text,filename:d.name};
            global.Views.load('visualizer');
        };
        if(d.records || d.gray) find('apply').onclick=()=>{
            try {
                const value=id=>{
                    const input=find(id);
                    check(input.value && input.checkValidity(),'Enter whole numbers in the indicated range.');
                    return Number(input.value);
                };
                if(d.records) {
                    const width=value('width'),step=value('step'),mode=find('mode').value;
                    d.tables.Segments=segments(d.records,width,step,mode);
                    Object.assign(d,{width,step,mode});
                    configure(d,'Segments');
                } else {
                    const next={...d,minimum:value('minimum'),dark:find('polarity').value==='Dark',threshold:value('cut')};
                    segmentImage(next);
                    Object.assign(d,next);
                    configure(d,'Regions');
                }
                render();
            } catch(e) {error(e.message);}
        };
        if(d.gray) {
            find('cut').oninput=e=>find('value').value=e.target.value;
            find('overlay').onchange=()=>mask();
            find('mask').onclick=()=>mask(true).toBlob(b=>save(b,d.name+'.mask.png'));
            bindImageFrame(d);
        }
        for(const key of ['type','x','y']) find(key).onchange=e=>{d[key]=e.target.value;d.zoom=null;refresh();};
        find('query').oninput=e=>{d.query=e.target.value;d.zoom=null;refresh();};
        find('prev').onclick=()=>{page--;grid();};
        find('next').onclick=()=>{page++;grid();};
        find('png').onclick=()=>find('chart').toBlob(b=>save(b,d.name+'.plot.png'));
        find('csv').onclick=()=>exportTable(d.columns,filtered,d.name+'.'+d.table+'.csv');
        find('mode-box').onclick=()=>{d.zoomMode='box';updatePlotZoomUI(d);};
        find('mode-pan').onclick=()=>{d.zoomMode='pan';updatePlotZoomUI(d);};
        find('zoom-in').onclick=()=>zoomPlotByFactor(d, 0.72);
        find('zoom-out').onclick=()=>zoomPlotByFactor(d, 1.38);
        find('zoom-reset').onclick=()=>{d.zoom=null;plot();};
        find('plot-expand').onclick=()=>global.PhonosDynamicUI?.openFrameZoom(find('plot-panel'), d.name+' · '+d.table);
        bindPlotInteractions(d);
        refresh();
    }
    function choose(row) {
        selected=row;
        page=Math.floor(filtered.indexOf(row)/25);
        grid();
        if(active.gray) mask();
        plot();
    }
    function refresh() {
        const d=active,q=d.query.toLowerCase();
        filtered=d.rows.filter(r=>!q || Object.values(r).some(v=>String(v??'').toLowerCase().includes(q)));
        if(d.sort) filtered.sort((a,b)=>{
            const x=a[d.sort],y=b[d.sort];
            return d.direction*(numeric(x)&&numeric(y)?Number(x)-Number(y):String(x??'').localeCompare(String(y??'')));
        });
        page=0;selected=null;
        if(d.gray) mask();
        grid();plot();
        if(find('stats').open) showStatistics();
    }
    function grid() {
        const d=active, start=25*page, rows=filtered.slice(start,start+25);
        find('count').textContent=`${rows.length?start+1:0}–${start+rows.length} of ${filtered.length} rows`;
        find('prev').disabled=!page;
        find('next').disabled=start+25>=filtered.length;
        find('csv').disabled=!filtered.length;
        find('grid').innerHTML=`<table><thead><tr>${d.columns.map((k,i)=>`<th><button data-sort="${i}">${escape(k)} ${k===d.sort?d.direction===1?'↑':'↓':''}</button></th>`).join('')}</tr></thead>
        <tbody>${rows.map((r,i)=>`<tr tabindex="0" data-row="${i}" aria-selected="${r===selected}">${d.columns.map(k=>{
            const v=Object.hasOwn(r,k)?r[k]:null;
            return `<td>${escape(typeof v==='number'?fmt(v):v)}</td>`;
        }).join('')}</tr>`).join('')}</tbody></table>`;
        find('grid').querySelectorAll('th button').forEach(b=>b.onclick=()=>{
            const key=d.columns[b.dataset.sort];
            d.direction=d.sort===key?-d.direction:1;
            d.sort=key;refresh();
        });
        find('grid').querySelectorAll('tbody tr').forEach(tr=>{
            tr.onclick=()=>choose(rows[tr.dataset.row]);
            tr.onkeydown=e=>{if(e.key==='Enter')tr.click();};
        });
        find('detail').textContent=selected?Object.entries(selected).map(([k,v])=>k+'  '+(v??'—')).join('   ·   '):'';
    }
    function plot() {
        chart?.destroy();chart=null;
        const d=active,hist=d.type==='Histogram';
        find('x').disabled=hist;
        const values=filtered.filter(r=>numeric(r[d.y])).map(r=>Number(r[d.y]));
        const {n,mean,sd,min,max}=summarize(values);
        find('metrics').innerHTML=Object.entries({'Valid Y':n,Mean:mean,'Sample SD':sd,Min:min,Max:max})
            .map(([k,v])=>`<div>${k}<strong>${fmt(v)}</strong></div>`).join('');
        const points=filtered.filter(r=>numeric(r[d.y])&&numeric(r[d.x]));
        const stride=Math.max(1,Math.ceil(points.length/2000));
        const sampled=points.filter((_,i)=>!(i%stride)||points[i]===selected);
        const bar=d.type==='Bar'||hist;
        const labels=[], data=[];
        if(hist && n) {
            const bins=min===max?1:Math.min(40,Math.ceil(Math.sqrt(n))), w=(max-min)/bins||1;
            for(let i=0;i<bins;i++) {labels.push(fmt(min+w*i));data.push(0);}
            values.forEach(v=>data[Math.min(bins-1,Math.floor((v-min)/w))]++);
        } else if(!hist) {
            sampled.forEach(r=>{labels.push(r[d.x]);data.push(bar?Number(r[d.y]):{x:Number(r[d.x]),y:Number(r[d.y])});});
        }
        find('png').disabled=!data.length;
        if (bar && data.length) {
            fullExtent={xMin:0,xMax:Math.max(0,labels.length-1),yMin:0,yMax:Math.max(...data,1)};
        } else if (!bar && data.length) {
            let xMin=Infinity,xMax=-Infinity,yMin=Infinity,yMax=-Infinity;
            for (const pt of data) {
                if (pt.x<xMin) xMin=pt.x;
                if (pt.x>xMax) xMax=pt.x;
                if (pt.y<yMin) yMin=pt.y;
                if (pt.y>yMax) yMax=pt.y;
            }
            const xPad=(xMax-xMin)*0.03||1, yPad=(yMax-yMin)*0.05||1;
            fullExtent={xMin:xMin-xPad,xMax:xMax+xPad,yMin:yMin-yPad,yMax:yMax+yPad};
        } else {
            fullExtent=null;
        }
        updatePlotZoomUI(d);
        const zoomHint=d.zoom ? 'Zoomed frame active · Double-click or Reset to fit · ' : 'Drag a frame to zoom · Scroll to zoom · Shift+drag to pan · ';
        find('note').textContent=!data.length?'No numeric points for this selection.':hist?
            zoomHint+'Bins labelled by lower edge · All valid Y values':`${sampled.length} of ${points.length} points · ${zoomHint}Select a point or row to inspect`;
        if(!data.length)return;
        const color='#aeaeb2', gridStyle={color:'#ffffff1a'};
        const axis=(text,bounds)=>({
            title:{display:true,text,color},
            ticks:{color,maxTicksLimit:10},
            grid:gridStyle,
            ...(bounds && Number.isFinite(bounds.min) ? {min:bounds.min} : {}),
            ...(bounds && Number.isFinite(bounds.max) ? {max:bounds.max} : {})
        });
        const xBounds=d.zoom ? {min:d.zoom.xMin,max:d.zoom.xMax} : null;
        const yBounds=(!bar && d.zoom) ? {min:d.zoom.yMin,max:d.zoom.yMax} : null;
        chart=new global.Chart(find('chart'),{
            type:bar?'bar':'scatter',
            data:{labels:bar?labels:undefined,datasets:[{data,showLine:d.type==='Line',
                backgroundColor:ctx=>!hist&&selected&&sampled[ctx.dataIndex]===selected?'#ffb83d':'#409cff',
                borderColor:'#409cff',borderWidth:1.5,pointRadius:ctx=>selected&&sampled[ctx.dataIndex]===selected?7:2.8}]},
            options:{animation:false,maintainAspectRatio:false,plugins:{legend:{display:false}},
                scales:{x:axis(hist?d.y:d.x,xBounds),y:axis(hist?'Count':d.y,yBounds)},
                onClick:(_,items,source)=>{
                    if (suppressNextChartClick) return;
                    // Chart.js must finish dispatch before choose() replaces the plot.
                    if(!hist && items.length) queueMicrotask(()=>{
                        if(chart===source) choose(sampled[items[0].index]);
                    });
                }}
        });
    }
    function demo() {
        const canvas=document.createElement('canvas');
        canvas.width=500;canvas.height=300;
        const ctx=canvas.getContext('2d');
        ctx.fillStyle='#111e32';ctx.fillRect(0,0,500,300);
        for(let i=0;i<24;i++) {
            const level=135+i*5;
            ctx.fillStyle=`rgb(${level},${level},${level})`;
            ctx.beginPath();ctx.arc(40+83*(i%6),37+74*Math.floor(i/6),6+(i*13)%26,0,Math.PI*2);ctx.fill();
        }
        const records=sequences('>Synthetic DNA\n'+'ATTACG'.repeat(30)+'GGCC'.repeat(40));
        add({name:'Example.fasta',records,width:50,step:50,mode:'Auto',tables:{Segments:segments(records,50,50,'Auto')}});
        add({name:'Example.png',...imageData(canvas)});
        add({name:'Example.csv',tables:{Data:Array.from({length:80},(_,i)=>({Time:i,Signal:Math.round(100+40*Math.sin(i/6)+i/2),Group:i<40?'A':'B'}))}});
    }
    global.PhonosAnalytics={
        supports(name) {
            return /\.(csv|tsv|png|jpe?g|bmp|webp|gif|avif|fa|fasta|faa|fna|pdb|ent|cif|mmcif|sdf|mol2?)$/i.test(name);
        },
        restore(pid,item,worksheet) {
            const book={...sheet.create(),raw:worksheet.raw,columns:worksheet.columns};
            const d={name:item.title,book,tables:{},editing:true,pid,links:item.links,
                source:'Snapshot '+item.id,provenance:item.notes};
            recalculate(d);
            add(d);
            global.Views.load('analytics');
        },
        async fromProject(id,name,pid) {
            try {
                const response=await fetch(`/download_file/${encodeURIComponent(id)}?view=true`);
                check(response.ok && !response.redirected,'Could not load the project file.');
                const blob=await response.blob();
                const d=await read(new File([blob],name,{type:blob.type}));
                add({...d,pid,links:['file:'+id]});
                global.Views.load('analytics');
            } catch(e) {global.Toast.error(e.message);}
        },
        mount(host) {
            root=document.createElement('div');root.className='an-suite';
            host.replaceChildren(root);
            let dragDepth=0;
            root.ondragenter=e=>{e.preventDefault();dragDepth++;root.classList.add('is-drag-over');};
            root.ondragover=e=>{e.preventDefault();root.classList.add('is-drag-over');};
            root.ondragleave=()=>{dragDepth=Math.max(0,dragDepth-1);if(!dragDepth)root.classList.remove('is-drag-over');};
            root.ondrop=e=>{e.preventDefault();dragDepth=0;root.classList.remove('is-drag-over');importFiles([...e.dataTransfer.files]);};
            render();
        },
        unmount(){chart?.destroy();chart=null;root=null;filtered=[];selected=null;fullExtent=null;},
        fromViewer(text,name) {
            if(text) {
                try {
                    const format=global.Views.inferMolVisFormat(text);
                    if(!/\.(pdb|ent|cif|mmcif|sdf|mol2?)$/i.test(name||'')) name=(name||'Structure')+'.'+format;
                    const existing=files.find(d=>d.name===name && d.text===text);
                    if(existing) active=existing;
                    else add({name,text,tables:molecular(text,name,global.Views)});
                } catch(e) {global.Toast.error(e.message);return;}
            }
            global.Views.load('analytics');
        }
    };
})(globalThis);
