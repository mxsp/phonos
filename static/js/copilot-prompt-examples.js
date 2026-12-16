/* Phonos Pandora — the rotating example prompts shown by the assistant's empty states.
 *
 * The dashboard widget types these out in its background feed and the Pandora page and
 * side panel reuse the same bank, so every surface suggests the same kind of work.
 * Purely decorative: the feed never reacts to the mouse and is hidden from screen readers.
 */
(function () {
    'use strict';

    // [verb, rest]. Keep this list short, concrete and true to the platform's capabilities.
    var PROMPTS = [
        ['Show me', 'the best structure of human EGFR kinase'],
        ['Show me', 'which of my jobs failed this week and why'],
        ['Show me', 'the pocket residues of my last docking result'],
        ['Show me', 'papers on KRAS G12C inhibitors from 2024'],
        ['Show me', 'how much compute I used this month'],
        ['Show me', 'the top-ranked pose in 3D, coloured by confidence'],
        ['Show me', 'every model I can run right now'],
        ['Show me', 'what changed in my project since yesterday'],
        ['Do', 'a variant effect scan on BRCA1 with AlphaGenome'],
        ['Do', 'a ProteinMPNN redesign of chain A and rank the sequences'],
        ['Do', 'an ADMET profile for this list of SMILES'],
        ['Do', 'a literature review on PROTAC linkers and save the key papers'],
        ['Do', 'a batch of five designs and wait for the results'],
        ['Do', 'a perturbation prediction for a MYC knockout with CellGemma'],
        ['Fold', 'this sequence with Boltz-2 and compare it to ESMFold'],
        ['Dock', 'these ligands against 6LU7 and rank them by score'],
        ['Compare', 'my last two jobs and plot the scores'],
        ['Design', 'sgRNAs for a TP53 knockout and plan the off-target check'],
        ['Find', 'the UniProt entry for the insulin receptor and import it'],
        ['Find', 'pockets on this protein with P2Rank'],
        ['Score', 'this mutation list for stability with ThermoMPNN'],
        ['Generate', 'molecules similar to this scaffold with MolMIM'],
        ['Open', 'the notebook and plot RMSD for my trajectory'],
        ['Open', 'the Model Library and tell me what is ready to deploy'],
        ['Explain', 'this pLDDT plot in plain words'],
        ['Draft', 'a report with references from my research journal'],
        ['Summarize', 'my project and suggest the next experiment'],
        ['Build', 'a knowledge graph of my project\'s proteins and papers'],
        ['Check', 'this ligand against the Lipinski rules'],
        ['Search', 'the web for the latest AlphaFold 3 benchmarks'],
    ];

    function shuffled(list) {
        for (var i = list.length - 1; i > 0; i--) {   // so the feed differs per visit
            var j = Math.floor(Math.random() * (i + 1));
            var t = list[i]; list[i] = list[j]; list[j] = t;
        }
        return list;
    }

    /* Type the prompts into `host`, one fading line at a time.
     *
     * options:
     *   maxLines    how many lines stay visible (default 6)
     *   lineClass   class for each line (default pa-example-line)
     *   verbClass   class for the leading verb (default pa-example-verb)
     *   typingClass added while a line types (default is-typing)
     *   prompts     override the bank
     */
    function start(host, options) {
        if (!host) return;
        options = options || {};
        var maxLines = options.maxLines || 6;
        var lineClass = options.lineClass || 'pa-example-line';
        var verbClass = options.verbClass || 'pa-example-verb';
        var typingClass = options.typingClass || 'is-typing';
        var bank = shuffled((options.prompts || PROMPTS).slice());
        var next = 0;

        function makeLine(pair) {
            var line = document.createElement('div');
            line.className = lineClass;
            var verb = document.createElement('span');
            verb.className = verbClass;
            verb.textContent = pair[0];
            var rest = document.createElement('span');
            line.appendChild(verb);
            line.appendChild(rest);
            host.appendChild(line);
            while (host.children.length > maxLines) host.removeChild(host.firstChild);
            return { line: line, rest: rest };
        }

        if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
            for (var i = 0; i < maxLines; i++) {
                var still = bank[i % bank.length];
                makeLine(still).rest.textContent = ' ' + still[1];
            }
            return;
        }

        function step() {
            if (!host.isConnected) return;                                              // the surface was left: stop
            if (document.hidden || !host.offsetParent) { setTimeout(step, 1000); return; }  // tab or widget hidden: wait
            var pair = bank[next++ % bank.length];
            var made = makeLine(pair);
            made.line.classList.add(typingClass);
            var text = ' ' + pair[1];
            var n = 0;
            function type() {
                if (!host.isConnected) return;
                n += 1;
                made.rest.textContent = text.slice(0, n);
                if (n < text.length) { setTimeout(type, 18 + Math.random() * 22); return; }
                made.line.classList.remove(typingClass);
                setTimeout(step, 900 + Math.random() * 700);
            }
            type();
        }
        step();
    }

    window.PhonosPromptExamples = { prompts: PROMPTS.slice(), start: start };
})();
