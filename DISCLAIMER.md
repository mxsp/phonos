# Legal, Scientific & Biosecurity Disclaimer

**PLEASE READ CAREFULLY BEFORE DEPLOYING OR USING PHONOS.**

## 1. Research Use Only (Not Medical, Clinical, or Diagnostic Advice)
Phonos is computational research orchestration software provided strictly **For Research Use Only (RUO)**.
- Phonos is **not** a medical device, in-vitro diagnostic (IVD), clinical decision-making system, or regulatory-validated instrument under EU MDR/IVDR, FDA 21 CFR, or any equivalent framework.
- All outputs produced through Phonos—including 3D protein/nucleic-acid structure predictions, pLDDT/PAE confidence metrics, protein-ligand docking poses, binding affinity estimates, *de novo* protein designs, DNA/RNA sequences, small-molecule SMILES, and AI Copilot responses—are **unverified probabilistic computational approximations**.
- Never use Phonos outputs to diagnose, treat, cure, or prevent any disease, or to administer any substance to humans or animals.

## 2. Wet-Lab Synthesis, Chemical Safety & Toxicity
Generated chemical structures (e.g., via `MolMIM`, `GenMol`, or custom endpoints) and engineered biological sequences (e.g., via `RFdiffusion`, `ProteinMPNN`, `Evo 2`, or custom endpoints) have **unknown toxicity, reactivity, immunogenicity, stability, and biological activity**.
- Any physical synthesis, expression, assay, or wet-lab handling of molecules or sequences designed with Phonos is performed **entirely at the user's and operating institution's sole risk and responsibility** under qualified laboratory safety oversight.
- Computational novelty does not imply freedom-to-operate; users are solely responsible for patent and intellectual-property clearance.

## 3. Biosecurity, Biosafety & Dual-Use Prohibition
You must **never** use Phonos or any connected model endpoint to:
- Design, mutate, enhance transmissibility/virulence, evade immune/diagnostic detection, or model regulated pathogens, Select Agents, biological toxins, bioweapons, or chemical weapons; or
- Violate national or international biosafety, biosecurity, gene-synthesis screening (e.g., IGSC / HHS frameworks), sanctions, or export-control laws (EU Dual-Use Regulation 2021/821, EAR, ITAR).

Operators of self-hosted Phonos instances are solely responsible for enforcing access controls, audit logging, and biosecurity screening appropriate for their jurisdiction and research institution.

## 4. Data protection and deployment
The repository is for independent use, including with operator-managed NIM endpoints. Installing Phonos does not enroll anyone in a service operated by FyreFlySystems GbR or make its hosted terms or privacy policy apply to an independent installation. Operators should identify the relevant controller and processors, publish their contact details and retention rules, and assess their own configuration. External computation, AI services, database queries, browser libraries and infrastructure providers can process data outside the installation or the EEA. Check the destination and permission to share before sending any data.

## 5. Third-Party Model Licenses & Commercial Restrictions
Phonos acts as a client/orchestrator for external or user-hosted models. Connecting an API key or self-hosted container does **not** grant you a license to the underlying model weights or service. In particular:
- **MolMIM** (via NVIDIA BioNeMo / NIM) is governed by the **NVIDIA AI Foundation Models Community License** and is restricted to **non-commercial research and development** unless you hold a separate commercial license from NVIDIA.
- **AlphaFold 3** weights are available only to non-commercial organizations on individual request from Google DeepMind, may not be redistributed, and their outputs may not be used to train similar structure-prediction models. **Nucleotide Transformer** (CC-BY-NC-SA-4.0) is non-commercial and share-alike. **GenMol** weights fall under the NVIDIA Open Model License. Code and weights of a model are often licensed differently, and some upstream weights licenses are unclear (marked "verify" in the Model Library): you are responsible for checking them.
- **Terms gate.** For models with restrictive terms the Model Library refuses to deploy until an administrator accepts them; the acceptance (who, when, terms version) is stored and written to the audit log. Accepting does not make the model commercially usable, and it does not replace reading the upstream terms.
- **Operator-hosted NVIDIA NIM.** Check the applicable container, runtime, model and weight terms for the versions you operate. Review any external dependencies separately. The repository grants no NVIDIA entitlement.
- **NVIDIA hosted NIM and BioNeMo services.** An API key authenticates a request. Check the specific account agreement, model card and applicable evaluation limits before exposing access to others. Do not assume a trial permits public previews, resale, production use or sending another user’s data. A local container can have separate distribution and runtime conditions.
- **Google services.** Google Sign-In, Gemini, AlphaGenome and AlphaFold 3 have distinct purposes and terms. Review the [Gemini API terms](https://ai.google.dev/gemini-api/terms) for the applicable billing tier and region. Check the [AlphaGenome terms](https://deepmind.google.com/science/alphagenome/model-terms) for eligibility and non-commercial research restrictions.
- **Sharing AlphaFold 3 results.** Check [output restrictions](https://github.com/google-deepmind/alphafold3/blob/main/OUTPUT_TERMS_OF_USE.md) before sharing, including limits on commercial recipients. Cite Abramson et al., Nature (2024), disclose modifications and prominently retain the applicable notice. If notices have been removed, follow section 5 of the use restrictions, including the terms copy and prescribed text file. This page cannot replace notices accompanying the results.
- **Other services.** Confirm the actual recipient, downstream processors, permitted data, retention, transfer safeguards and charges before using external AI, search, storage or custom services. Third-party names identify their services. No sponsorship, endorsement or additional license is implied.
- See [THIRD_PARTY_LICENSES.md](./THIRD_PARTY_LICENSES.md) for model and library attributions.
