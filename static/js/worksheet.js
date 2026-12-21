/* Spreadsheet calculations. Only the grammar below is accepted, never JavaScript. */
(function (global) {
    'use strict';
    function column(index) {
        let name = '';
        for (let i = index + 1; i; i = Math.floor((i - 1) / 26)) {
            name = String.fromCharCode(65 + (i - 1) % 26) + name;
        }
        return name;
    }
    function address(token) {
        const match = /^([A-Z]+)([1-9]\d*)$/.exec(token);
        if (!match) throw Error('#REF!');
        let col = 0;
        for (const ch of match[1]) col = 26 * col + ch.charCodeAt(0) - 64;
        return [+match[2] - 1, col - 1];
    }
    function statistics(values) {
        const sorted = values.slice().sort((a,b) => a-b);
        const n = sorted.length;
        let mean = 0, m2 = 0, sum = 0;
        values.forEach((v,i) => {
            const delta = v - mean;
            mean += delta / (i + 1);
            m2 += delta * (v - mean);
            sum += v;
        });
        function quantile(p) {
            if (!n) return null;
            const i = (n - 1) * p;
            return sorted[Math.floor(i)] + (i % 1) * (sorted[Math.ceil(i)] - sorted[Math.floor(i)]);
        }
        const variance = n > 1 ? m2 / (n - 1) : null;
        return {Count:n, Sum:sum, Mean:n ? mean : null, Median:quantile(.5),
            Min:sorted[0] ?? null, Q1:quantile(.25), Q3:quantile(.75), Max:sorted[n-1] ?? null,
            'Sample SD':n>1 ? Math.sqrt(variance) : null, 'Sample variance':variance};
    }
    function regression(pairs) {
        let xMean=0, yMean=0, xx=0, xy=0, yy=0;
        pairs.forEach(([x,y],i) => {
            const dx=x-xMean, dy=y-yMean;
            xMean += dx/(i+1);
            yMean += dy/(i+1);
            xx += dx*(x-xMean);
            xy += dx*(y-yMean);
            yy += dy*(y-yMean);
        });
        const r = xx && yy ? xy / Math.sqrt(xx) / Math.sqrt(yy) : null;
        const slope = xx ? xy/xx : null;
        return {Pairs:pairs.length, 'Pearson r':r, 'R²':r===null ? null : r*r,
            Slope:slope, Intercept:xx ? yMean-slope*xMean : null};
    }
    const functions = Object.freeze({
        SUM:'Sum', COUNT:'Count', AVERAGE:'Mean', MEDIAN:'Median', MIN:'Min', MAX:'Max',
        'STDEV.S':'Sample SD', STDEV:'Sample SD', 'VAR.S':'Sample variance', VAR:'Sample variance'
    });
    function expression(input, cell, range) {
        if (input.length > 1024) throw Error('#LIMIT!');
        const tokens = input.toUpperCase().match(/\d+(?:\.\d*)?(?:E[+-]?\d+)?|\.\d+|[A-Z]+[0-9]+|[A-Z.]+|\S/g) || [];
        let i=0;
        const take = t => tokens[i] === t && !!tokens[i++];
        function expect(t) { if (!take(t)) throw Error('#ERROR!'); }
        function atom() {
            if (take('-')) return -atom();
            if (take('+')) return atom();
            if (take('(')) {
                const v = sum();
                expect(')');
                return v;
            }
            const token = tokens[i++];
            if (Number.isFinite(Number(token))) return Number(token);
            if (Object.hasOwn(functions, token)) {
                expect('(');
                const values = [];
                do {
                    if (tokens[i+1] === ':') {
                        const start = address(tokens[i++]);
                        i++;
                        range(start, address(tokens[i++]), values);
                    } else if (/^[A-Z]+\d+$/.test(tokens[i]) && [',',')'].includes(tokens[i+1])) {
                        const value = cell(...address(tokens[i++]));
                        if (typeof value === 'number') values.push(value);
                    } else values.push(sum());
                } while (take(','));
                expect(')');
                const result = statistics(values)[functions[token]];
                if (result === null) throw Error('#DIV/0!');
                return result;
            }
            if (!/^[A-Z]+\d+$/.test(token)) throw Error('#ERROR!');
            const value = cell(...address(token));
            if (value === '') return 0;
            if (typeof value !== 'number') throw Error('#VALUE!');
            return value;
        }
        function product() {
            let v=atom();
            while (true) {
                if (take('*')) v*=atom();
                else if (take('/')) {
                    const divisor=atom();
                    if (!divisor) throw Error('#DIV/0!');
                    v/=divisor;
                } else return v;
            }
        }
        function sum() {
            let v=product();
            while (true) {
                if (take('+')) v+=product();
                else if (take('-')) v-=product();
                else return v;
            }
        }
        const result=sum();
        if (i!==tokens.length) throw Error('#ERROR!');
        if (!Number.isFinite(result)) throw Error('#NUM!');
        return result;
    }

    function calculate(raw) {
        const result = raw.map(() => []);
        const visiting = new Set(), errors = new Map();
        let budget=2000000;
        function read(r,c) {
            if (r<0 || c<0 || r>=raw.length || c>=raw[0].length) throw Error('#REF!');
            const id=r*raw[0].length+c;
            if (errors.has(id)) throw Error(errors.get(id));
            if (result[r][c] !== undefined) return result[r][c];
            if (visiting.has(id)) throw Error('#CYCLE!');
            if (visiting.size >= 100) throw Error('#LIMIT!');
            const text=raw[r][c];
            visiting.add(id);
            try {
                let v=text;
                if (text.startsWith('=')) v=expression(text.slice(1),read,range);
                else if (text.startsWith("'")) v=text.slice(1);
                else if (text.trim() && Number.isFinite(Number(text))) v=Number(text);
                result[r][c]=v;
                return v;
            } catch (e) {
                errors.set(id,e.message);
                throw e;
            } finally { visiting.delete(id); }
        }
        function range([r,c],[endR,endC],out) {
            if (r>endR || c>endC) throw Error('#REF!');
            for (let y=r; y<=endR; y++) {
                for (let x=c; x<=endC; x++) {
                    if (--budget<0) throw Error('#LIMIT!');
                    const v=read(y,x);
                    if (typeof v==='number') out.push(v);
                }
            }
        }
        raw.forEach((row,r) => row.forEach((_,c) => {
            try { read(r,c); } catch (e) { result[r][c]=e.message; }
        }));
        return result;
    }

    function resize(raw, height, width) {
        if (height>10000 || width>128 || height*width>100000)
            throw Error('Worksheet limit reached. Use up to 10,000 rows, 128 columns and 100,000 cells.');
        return Array.from({length:height},(_,i) =>
            Array.from({length:width},(_,j) => raw[i]?.[j] ?? ''));
    }
    function create(columns=[], rows=[]) {
        const width=Math.max(6,columns.length);
        const raw=resize([],Math.max(20,rows.length),width);
        rows.forEach((row,r) => columns.forEach((k,c) => {
            const v=String(Object.hasOwn(row,k) ? row[k] ?? '' : '');
            raw[r][c]=/^[=']/.test(v) ? "'"+v : v;
        }));
        return {raw,columns,undo:[],redo:[],r:0,c:0};
    }
    function edit(sheet, block, r=sheet.r, c=sheet.c) {
        const {raw}=sheet;
        const h=Math.max(raw.length,r+block.length);
        const w=block.reduce((max,row)=>Math.max(max,c+row.length),raw[0].length);
        const next=resize(raw,h,w);
        block.forEach((row,y)=>row.forEach((value,x)=>{next[r+y][c+x]=value;}));
        sheet.undo.push(raw);
        if (sheet.undo.length>20) sheet.undo.shift();
        sheet.redo=[];
        sheet.raw=next;
    }
    function history(sheet, direction) {
        if (!sheet[direction].length) return;
        sheet[direction==='undo'?'redo':'undo'].push(sheet.raw);
        sheet.raw=sheet[direction].pop();
        sheet.r=Math.min(sheet.r,sheet.raw.length-1);
        sheet.c=Math.min(sheet.c,sheet.raw[0].length-1);
    }
    const api={calculate,statistics,regression,column,create,edit,history};
    if (typeof module !== 'undefined' && module.exports) module.exports=api;
    else global.PhonosWorksheet=api;
})(globalThis);
