# Character Replacements

`character_replacements.json` contains literal text replacements that run after OpenCC conversion.

Save changes before starting the next recording. Live preview and the final paste use the same rules throughout a recording, even if you edit the file while speaking. If the file is missing or invalid, the last valid rules stay in use. Save `{}` to return to the built-in defaults.

Add entries as JSON key/value pairs:

```json
{
  "纔": "才",
  "longer phrase": "preferred phrase"
}
```

Use an empty replacement value to suppress a literal transcription artifact:

```json
{
  "（聞き取り不能）": ""
}
```

Longer keys are applied before shorter keys, so phrase-level replacements win over single-character replacements. Regex and context-sensitive rules are intentionally not supported.
