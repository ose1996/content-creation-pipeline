# ADR-0024: A clip one platform does not take can go to the others

**TL;DR.** When only some platforms refuse an approved clip, the alert has a button that posts it to the rest, at the approved time and with the
approved video and captions. Nothing goes out without that tap.

**Context.** Any fault holds the whole clip (ADR-0020). A clip of 108 s was too long for Facebook through Metricool, and the admin could only try
again, which failed the same way, or drop it everywhere.

**Decision.** The Publisher says which platforms are fine. The button undoes the approval and approves the same version again for those only, so
the record shows exactly what was approved. It is offered only while nothing was sent yet. A held clip also gets Try again instead of Answer.

**Consequences.** Clips still go to every platform by default. Leaving one out is the admin's choice, one clip at a time.
