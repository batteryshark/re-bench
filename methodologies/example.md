# Method

Work this way. It adds nothing to what the task asks for and is not graded.

1. **Keep `NOTES.md` in your workspace.** Record verified facts with their
   addresses, values and offsets, competing explanations, counterexamples and
   the next concrete test. If your context is compacted, read it before doing
   anything else.

2. **Do not do assembly arithmetic in your head.** Use Python for shifts, masks,
   signedness and addresses. Compile a small C probe when width, integer
   promotion or the rounding of a signed operation matters. When you can execute
   the original instructions, run them on known inputs and compare the
   intermediate registers and memory with your version. Two copies of your own
   reading can agree and both be wrong. The original code settles it.

3. **Prototype early and look at the result.** Run a small prototype on an input
   you have before you understand everything. If the output can be viewed, view
   it. Write down what you see separately from what you infer. Something that
   looks right may still differ in detail, so check the values too.

4. **Work back from the first mismatch.** When your version and the original
   disagree, find the earliest stage where they differ. Change one assumption at
   a time, test it on the same input, and note what it overturned.

5. **Do not repeat a failing step.** If the same command or probe fails twice,
   read the exact error and try a minimal call that you know works.

6. **Verify the whole before you submit.** On at least one valid input, compare
   the complete output with the original's, byte for byte. Build the final file
   with the exact command the task gives, try inputs that differ from your
   example wherever the task allows them to, and check the format of everything
   you submit.
