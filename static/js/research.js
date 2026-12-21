/* Project-scoped sample and experiment registry. All user strings are text. */
(function (global) {
    'use strict';
    const kinds = {sample:'Samples', experiment:'Experiments', analysis:'Analyses'};
    const labels = {sample:'Location', experiment:'Objective', analysis:'Source'};
    const endpoint = pid => `/api/projects/${encodeURIComponent(pid)}/research`;
    const load = url => global.API.get(url, {skipCache:true,cacheTTL:0,cache:'no-store'});
    const ref = item => item.kind + ':' + item.id;
    function element(tag, text, cls) {
        const node = document.createElement(tag);
        if (text != null) node.textContent = text;
        if (cls) node.className = cls;
        return node;
    }
    function button(label, action, cls) {
        const b = element('button', label, cls);
        b.type = 'button';
        b.onclick = action;
        return b;
    }
    function control(label, input) {
        const node = element('label',label);
        node.append(input);
        return node;
    }
    function modal(title) {
        const dialog = element('dialog',null,'rs-ui rs-modal');
        const heading = element('h2',title);
        heading.id = 'rs-heading';
        dialog.setAttribute('aria-labelledby',heading.id);
        dialog.append(heading);
        dialog.onclose = () => dialog.remove();
        document.body.append(dialog);
        dialog.showModal();
        return dialog;
    }
    function choices(container, data, kind, current) {
        const refs = data.resources.slice();
        for (const item of data.records) {
            if ((item.kind==='sample' && kind!=='sample') ||
                (item.kind==='experiment' && kind==='analysis')) {
                refs.unshift({ref:ref(item),title:item.title+' · '+item.id.slice(0,8)});
            }
        }
        container.replaceChildren();
        const field = element('fieldset', null, 'rs-options');
        field.append(element('legend','Linked records and resources'));
        const search = element('input');
        search.type='search';
        search.placeholder='Filter by name or ID';
        search.setAttribute('aria-label',search.placeholder);
        const box = element('div');
        const missing = current.filter(key=>!refs.some(r=>r.ref===key));
        if (missing.length) field.append(element('small','Unavailable references will be removed on save. '+missing.join(', ')));
        const entries=refs.map(item=>{
            const input=element('input');
            input.type='checkbox';
            input.value=item.ref;
            input.checked=current.includes(item.ref);
            const label=element('label');
            const [type,id]=item.ref.split(':');
            label.title=item.ref;
            label.append(input,element('span',type,'rs-tag'),document.createTextNode(item.title+' · '+id.slice(0,8)));
            box.append(label);
            return {label,input,match:(item.title+' '+item.ref).toLowerCase()};
        });
        search.oninput=()=>entries.forEach(e=>{e.label.hidden=!e.match.includes(search.value.toLowerCase());});
        if(entries.length) field.append(search,box);
        else field.append(element('small','No available references in this project.'));
        container.append(field);
        return ()=>entries.filter(e=>e.input.checked).map(e=>e.input.value);
    }

    async function edit({pid,data,item,kind,after,snapshot}) {
        const saving=kind==='analysis';
        const dialog=modal(saving?'Save to project':(item?'Edit ':'New ')+kind);
        const form=element('form');
        const project=element('select'), title=element('input'), state=element('select');
        const label=element('input'), notes=element('textarea'), links=element('div');
        const alert=element('div',null,'rs-error');
        alert.setAttribute('role','alert');
        title.required=true;
        title.maxLength=160;
        title.value=item?.title || snapshot?.title.slice(0,160) || '';
        title.placeholder=kind==='sample'?'Name or sample code':'Name';
        label.maxLength=240;
        label.value=item?.label || snapshot?.source.slice(0,240) || '';
        notes.maxLength=6000;
        notes.rows=3;
        notes.value=item?.notes || snapshot?.notes || '';
        if(saving) {
            project.required=true;
            form.append(element('p',snapshot.message+' Project members can read the saved copy, including hidden rows in a worksheet.'),
                control('Project',project));
        } else {
            data.states[kind].forEach(s=>state.add(new Option(s,s)));
            if(item) state.value=item.state;
        }
        form.append(control('Name',title));
        if(!saving) form.append(control('Status',state));
        form.append(control(labels[kind],label),control('Notes',notes),links,alert);
        const actions=element('div',null,'rs-actions');
        const submit=element('button',saving?'Save snapshot':'Save','rs-primary');
        submit.type='submit';
        actions.append(button('Cancel',()=>dialog.close()),submit);
        form.append(actions);
        dialog.append(form);
        let selected=()=>[], request=0;
        form.onsubmit=async e=>{
            e.preventDefault();
            if (submit.disabled || !title.value.trim()) {
                alert.textContent='Enter a name.';
                return;
            }
            submit.disabled=true;
            project.disabled=true;
            const body={kind,title:title.value,label:label.value,notes:notes.value,links:selected()};
            if(saving) body.worksheet=snapshot.worksheet;
            else body.state=state.value;
            try {
                let response;
                if(item) {
                    body.revision=item.revision;
                    response=await global.API.put(endpoint(pid)+'/'+item.id,body);
                } else response=await global.API.post(endpoint(pid),body);
                dialog.close();
                if (after) after(response.record);
                if (saving) global.Toast.success('Snapshot saved in '+project.selectedOptions[0].text+' → Research');
            } catch(err) {
                alert.textContent=err.message;
                submit.disabled=false;
                project.disabled=false;
            }
        };
        if(!saving) {
            selected=choices(links,data,kind,item?.links||[]);
            title.focus();
            return;
        }
        submit.disabled=true;
        project.onchange=async()=>{
            const token=++request;
            links.replaceChildren();
            submit.disabled=true;
            alert.textContent='';
            pid=project.value;
            if(!pid) return;
            try {
                const registry=await load(endpoint(pid));
                if(token!==request || !dialog.open) return;
                if(!registry.writable) throw Error('You have read-only access to this project.');
                selected=choices(links,registry,kind,String(snapshot.pid)===pid?snapshot.links:[]);
                submit.disabled=false;
            } catch(err) {if(token===request) alert.textContent=err.message;}
        };
        try {
            const projects=await load('/api/projects');
            project.add(new Option('Choose a project',''));
            for(const p of projects) project.add(new Option(p.name,String(p.id)));
            if(!projects.length) alert.textContent='Create or join a project first.';
            if(snapshot.pid && projects.some(p=>String(p.id)===String(snapshot.pid))) {
                project.value=String(snapshot.pid);
                await project.onchange();
            }
        } catch(err) {alert.textContent=err.message;}
    }

    function mount(host,pid) {
        const root=element('section',null,'rs-ui rs-workspace');
        root.dataset.projectId=pid;
        host.replaceChildren(root);
        let data,filter='',query='',active,request=0;
        const url=endpoint(pid);
        async function reload(id) {
            const token=++request;
            root.replaceChildren(element('p','Loading research records…'));
            try {
                const response=await load(url);
                if(token!==request || !root.isConnected) return;
                data=response;
                active=id;
                render();
            } catch(err) {
                root.replaceChildren(element('p',err.message,'rs-error'),button('Try again',()=>reload()));
            }
        }
        function saved(item) {
            query='';filter=item.kind;
            reload(item.id);
        }
        function select(item) {
            filter=item.kind;query='';active=item.id;
            render();
        }
        function inspect(item,panel) {
            panel.replaceChildren();
            delete panel.dataset.recordId;
            if(!item) {
                panel.append(element('h3',query?'No matches':'No records yet'),
                    element('p',query?'Try another search.':'Add a sample or experiment here, or save a worksheet from Analytics.'));
                return;
            }
            panel.dataset.recordId=item.id;
            panel.dataset.revision=item.revision;
            panel.dataset.kind=item.kind;
            const actions=element('div',null,'rs-actions');
            actions.append(element('span',item.state,'rs-tag'));
            if(data.writable && item.kind!=='analysis') {
                actions.append(button('Edit',()=>edit({pid,data,item,kind:item.kind,after:saved})));
            }
            if(item.kind==='analysis') {
                actions.append(button('Open worksheet ↗',async e=>{
                    const btn=e.currentTarget;
                    btn.disabled=true;
                    try {
                        const result=await load(url+'/'+item.id+'/worksheet');
                        if(panel.isConnected) global.PhonosAnalytics.restore(pid,item,result.worksheet);
                    } catch(err) {global.Toast.error(err.message);}
                    finally {btn.disabled=false;}
                },'rs-primary'));
            }
            panel.append(actions,element('h3',item.title),element('code',ref(item)),
                element('p',`${item.author||'Former member'} · ${item.saved.slice(0,19)} · Revision ${item.revision}`));
            if(item.label) panel.append(element('h4',labels[item.kind]),element('div',item.label));
            if(item.notes) panel.append(element('h4','Notes'),element('div',item.notes,'rs-notes'));
            if(item.kind==='analysis') panel.append(element('p',`${item.rows} rows × ${item.columns} columns`));
            const related=data.records.filter(r=>r.links.includes(ref(item)));
            if(item.links.length || related.length) panel.append(element('h4','Connections'));
            for(const key of item.links) {
                const match=data.records.find(r=>ref(r)===key);
                const resource=data.resources.find(r=>r.ref===key);
                if(match) {
                    const rev=item.linked_revisions?.[key];
                    const note=rev && rev!==match.revision ? ` · linked at revision ${rev}, now ${match.revision}` : '';
                    panel.append(button(match.kind+' · '+match.title+note+' ↗',()=>select(match),'rs-link'));
                }
                else if(key.startsWith('file:') && resource && global.PhonosAnalytics.supports(resource.title)) {
                    panel.append(button('file · '+resource.title+' ↗',
                        ()=>global.PhonosAnalytics.fromProject(key.slice(5),resource.title,pid),'rs-link'));
                } else panel.append(element('p',(resource?.title||'Unavailable')+' · '+key));
            }
            for(const other of related) panel.append(button(other.kind+' · '+other.title+' ↗',()=>select(other),'rs-link'));
            if(item.revision>1) {
                const history=element('details');
                history.append(element('summary','Previous revisions'));
                history.ontoggle=async()=>{
                    if(!history.open || history.children.length>1) return;
                    try {
                        const result=await load(url+'/'+item.id);
                        for (const r of result.history.slice(1)) history.append(
                            element('h4',`Revision ${r.revision} · ${r.state} · ${r.author || 'Former member'}`),
                            element('p',r.saved.slice(0,19)),element('div',[r.title,r.label,r.notes,...r.links].filter(Boolean).join('\n'),'rs-notes'));
                    } catch(err) {global.Toast.error(err.message);}
                };
                panel.append(history);
            }
        }
        function render() {
            const header=element('div',null,'rs-actions');
            header.append(element('h2','Research'),button('Refresh',()=>reload(active)));
            if(data.writable) {
                for(const kind of ['sample','experiment']) header.append(
                    button('New '+kind,()=>edit({pid,data,kind,after:saved}),kind==='experiment'?'rs-primary':''));
            } else header.append(element('small','Read only'));
            const controls=element('div',null,'rs-actions');
            const tabs=element('div',null,'rs-tabs');
            for(const [key,name] of Object.entries({'':'All',...kinds})) {
                const n=data.records.filter(r=>!key||r.kind===key).length;
                const tab=button(name+' '+n,()=>{filter=key;render();});
                tab.setAttribute('aria-pressed',String(filter===key));
                tabs.append(tab);
            }
            const search=element('input');
            search.type='search';
            search.placeholder='Search records, IDs or notes';
            search.setAttribute('aria-label',search.placeholder);
            search.value=query;
            controls.append(tabs,search);
            const split=element('div',null,'rs-split');
            const list=element('div',null,'rs-list'), panel=element('article');
            split.append(list,panel);
            root.replaceChildren(header,controls,split);
            function update() {
                const hits=data.records.filter(r=>(!filter||r.kind===filter) &&
                    [r.id,r.state,r.title,r.notes,r.label,...r.links].join(' ').toLowerCase().includes(query.toLowerCase()));
                const item=hits.find(r=>r.id===active)||hits[0];
                list.replaceChildren();
                for(const hit of hits) {
                    const b=button('',()=>{active=hit.id;update();});
                    b.append(element('strong',hit.title),element('small',hit.kind+' · '+hit.state+' · '+hit.id.slice(0,8)));
                    b.setAttribute('aria-pressed',String(hit===item));
                    list.append(b);
                }
                inspect(item,panel);
            }
            search.oninput=()=>{query=search.value;update();};
            update();
        }
        reload();
    }
    // Publish only the selected ID. Pandora must fetch notes and cells through its scoped tools.
    global.PhonosViewContext=global.PhonosViewContext||{};
    global.PhonosViewContext.project=()=>{
        const panel=document.querySelector('#project-research article[data-record-id]');
        if(!panel || !panel.getClientRects().length) return null;
        const {recordId,kind,revision}=panel.dataset;
        return {entity:{type:'project',id:Number(panel.closest('.rs-workspace').dataset.projectId)},
            selection:[{type:'registry',id:recordId,label:kind+' revision '+revision}],
            settings:{tab:'Research'}};
    };
    global.PhonosResearch={mount,saveSnapshot:snapshot=>edit({kind:'analysis',snapshot})};
})(globalThis);
