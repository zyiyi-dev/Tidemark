"""Static guard for Chinese text passed directly to SwiftUI presentation APIs."""

from pathlib import Path
import re


SWIFT = Path(__file__).resolve().parents[2] / "macos/Sources/TidemarkApp"
HAN = re.compile(r"[\u3400-\u9fff]")
LITERAL = re.compile(r'"(?:\\.|[^"\\])*"')
UI_CALL = re.compile(
    r"\b(?:Text|Button|Label|Toggle|Picker|TextField|SecureField|Menu|"
    r"ProgressView|DisclosureGroup|Window)\s*\(\s*$"
)
# Fixed text resolved for the App language: a plain key, a key with
# parameters, or an `AppText`.
LOCALIZED = re.compile(r"\.localizedDisplay\(for: appLanguage[,)]|\.resolved\(appLanguage\)")
UI_MODIFIER = re.compile(
    r"\.(?:help|accessibilityLabel|accessibilityHint|accessibilityValue|"
    r"navigationTitle|navigationSubtitle|confirmationDialog)\s*\(\s*$"
)

# Language names deliberately show both scripts so either option is recognizable
# before the user changes the App language. The Vault folder is stored under its
# literal name; it must never be translated as a filesystem path.
EXEMPTIONS = {
    ("SettingsView.swift", "Chinese 中文"): "bilingual language selector",
    ("SettingsView.swift", "English 英文"): "bilingual language selector",
    ("JobDetailView.swift", "待归类"): "literal Vault folder name inside a localized sentence",
    ("Workspace.swift", "用户确认的现有目录：\\(relative)"): "category metadata sent to the organizer, not presented as UI text",
    ("WorkspaceSync.swift", "用户确认的新分类：\\(candidate)"): "category metadata sent to the organizer, not presented as UI text",
}


def test_chinese_swift_ui_literals_have_an_english_path() -> None:
    resources = (SWIFT / "Resources/en.lproj/Localizable.strings").read_text()
    keys = set(re.findall(r'^"((?:\\.|[^"\\])*)"\s*=', resources, re.M))
    missing = []
    for path in sorted(SWIFT.glob("*.swift")):
        lines = path.read_text().splitlines()
        for number, line in enumerate(lines, 1):
            if line.lstrip().startswith(("//", "*")):
                continue
            if re.search(r"\bText\s*\(", line) and "?" in line:
                expression = " ".join(lines[number - 1:number + 3])
                conditional = [
                    match.group()[1:-1] for match in LITERAL.finditer(expression)
                    if HAN.search(match.group())
                    and (path.name, match.group()[1:-1]) not in EXEMPTIONS
                ]
                if conditional and not LOCALIZED.search(expression):
                    missing.append(f"{path.name}:{number}: conditional UI text: {', '.join(conditional)}")
            for literal in LITERAL.finditer(line):
                value = literal.group()[1:-1]
                if not HAN.search(value):
                    continue
                prefix = line[:literal.start()]
                suffix = line[literal.end():]
                if not (UI_CALL.search(prefix) or UI_MODIFIER.search(prefix)
                        or re.search(r"\b(?:title|description|prompt|minimumLabel|maximumLabel|recheckAllTitle):\s*$", prefix)):
                    continue
                if (path.name, value) in EXEMPTIONS:
                    continue
                if LOCALIZED.search(suffix):
                    continue
                if "\\(" in value:
                    missing.append(f"{path.name}:{number}: interpolated UI text: {value}")
                elif value not in keys:
                    missing.append(f"{path.name}:{number}: missing English key: {value}")
                elif any("Alert(" in previous for previous in lines[max(number - 8, 0):number - 1]):
                    # Alert buttons use Text values that do not inherit the view's
                    # presentation locale reliably; they must resolve explicitly.
                    missing.append(f"{path.name}:{number}: Alert text needs AppLocalization: {value}")
    assert not missing, "Unlocalized Chinese Swift UI literals:\n" + "\n".join(missing)
