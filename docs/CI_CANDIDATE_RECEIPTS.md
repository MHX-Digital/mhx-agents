# Exact candidate CI receipts

A successful check on a head commit alone does not establish which pull-request base was tested. Each Python matrix job records the checkout before QA and rechecks it afterward. The receipt contains the repository, workflow run and attempt, tested commit/tree/parents, and explicit PR base/head (or pushed branch/after). It also carries hashes of the workflow and producer bytes. It never retains raw event bodies, environment contents or machine paths.

The workflow uploads one immutable receipt per attempt and Python version with seven-day retention, using read-only repository permissions. The before-QA artifact alone is not proof of success: a trusted consumer must authenticate its Actions provenance and require successful record, upload and final recheck steps in the same successful job/run/attempt. Both Python versions must belong to the same run attempt and tested candidate. The consumer must approve workflow and producer hashes independently and re-read the current PR base/head immediately before integration. Missing or inconsistent evidence denies integration.

`workflow_dispatch` retains the existing validation and canary behavior; it is not promoted to proof of a new PR base/head pair. The producer performs read-only Git inspection and creates only its requested receipt. It is not an authorization service or a sandbox.

Run the disposable Git and synthetic event tests with:

```sh
python -m pytest -q tests/test_candidate_receipt.py
```

The test events use fictitious repositories. A passing fixture does not prove authenticated artifact retrieval in a consumer environment.
