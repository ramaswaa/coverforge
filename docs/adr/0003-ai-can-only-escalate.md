# 3. The AI step can only escalate

**Status:** accepted

**Context.** Broker notes are untrusted text, and a model that reads them can be wrong or manipulated.

**Decision.** The model returns signal codes and quotes, nothing else. Code checks that each code is configured and each
quote is in the notes. A finding can send a case to a person. It cannot price, approve, decline or remove a referral.
If the model is down or its answer is unusable, a person looks.

**Consequences.** A manipulated model can still *miss* something, so its miss rate needs an eval before real use. More cases
reach people than strictly needed. That is the intended direction of error.

**Regulation.** The samples are commercial cyber and property cover. Pricing life or health insurance for individuals is
treated as high-risk by the EU AI Act, so adding such a product needs a fresh legal and design review.
