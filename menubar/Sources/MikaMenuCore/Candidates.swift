import Foundation

private struct Suggestion: Decodable {
  let cli: String
  let environment: [String: String]
  let viewOnly: Bool?

  enum CodingKeys: String, CodingKey {
    case cli, environment
    case viewOnly = "view_only"
  }
}

extension Configuration {
  public static let keys = ["MIKA_HOME", "MIKA_CONFIG", "MIKA_DATA_DIR", "MIKA_RECORDER"]

  public var valid: Bool {
    executable.hasPrefix("/") && !executable.contains("\0")
      && FileManager.default.isExecutableFile(atPath: executable)
      && (try? URL(fileURLWithPath: executable).resolvingSymlinksInPath()
        .resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
      && overrides.allSatisfy { key, path in
        Self.keys.contains(key) && !path.contains("\0") && (path.isEmpty || path.hasPrefix("/"))
      }
  }

  public var trustedCandidate: Bool {
    guard valid else { return false }
    let target = URL(fileURLWithPath: executable).resolvingSymlinksInPath()
    guard let attributes = try? FileManager.default.attributesOfItem(atPath: target.path),
      attributes[.type] as? FileAttributeType == .typeRegular,
      attributes[.ownerAccountID] as? UInt32 == getuid(),
      let mode = attributes[.posixPermissions] as? Int
    else { return false }
    return mode & 0o022 == 0
  }

  private static func privateItem(_ url: URL, directory: Bool) -> Bool {
    guard let attributes = try? FileManager.default.attributesOfItem(atPath: url.path),
      attributes[.ownerAccountID] as? UInt32 == getuid(),
      attributes[.type] as? FileAttributeType == (directory ? .typeDirectory : .typeRegular),
      attributes[.posixPermissions] as? Int == (directory ? 0o700 : 0o600)
    else { return false }
    return directory || (attributes[.size] as? Int ?? .max) <= 65536
  }

  private static func trustedHint(home: URL) -> Configuration? {
    let hint = home.appendingPathComponent("Library/Application Support/Mika/cli.json")
    guard privateItem(hint.deletingLastPathComponent(), directory: true),
      privateItem(hint, directory: false),
      let data = try? Data(contentsOf: hint),
      let suggestion = try? JSONDecoder().decode(Suggestion.self, from: data)
    else { return nil }
    let config = Configuration(
      executable: suggestion.cli, overrides: suggestion.environment,
      viewOnly: suggestion.viewOnly ?? false)
    return config.trustedCandidate ? config : nil
  }

  public static func atLaunch(
    defaults: UserDefaults, home: URL = FileManager.default.homeDirectoryForCurrentUser
  ) -> Configuration {
    let saved = Configuration(
      executable: defaults.string(forKey: "cli") ?? "",
      overrides: defaults.dictionary(forKey: "environment") as? [String: String] ?? [:],
      viewOnly: defaults.bool(forKey: "viewOnly"))
    guard saved.executable.isEmpty, let hint = trustedHint(home: home) else { return saved }
    hint.save(to: defaults)
    return hint
  }

  public func save(to defaults: UserDefaults) {
    defaults.set(overrides, forKey: "environment")
    defaults.set(viewOnly, forKey: "viewOnly")
    defaults.set(executable, forKey: "cli")
  }

  // Only the private hint can be applied at launch. Other locations are manual choices.
  public func candidates(
    home: URL = FileManager.default.homeDirectoryForCurrentUser, app: URL = Bundle.main.bundleURL
  ) -> [Configuration] {
    guard executable.isEmpty, overrides.values.allSatisfy({ $0.isEmpty }) else { return [] }
    var found: [Configuration] = []
    if let hint = Self.trustedHint(home: home) { found.append(hint) }
    var dir = app.deletingLastPathComponent()
    while dir.path != "/" {
      if dir.lastPathComponent == "menubar",
        FileManager.default.fileExists(atPath: dir.appendingPathComponent("Package.swift").path)
      {
        let script = dir.deletingLastPathComponent().appendingPathComponent(".venv/bin/mika")
        found.append(.init(executable: script.path))
        break
      }
      dir = dir.deletingLastPathComponent()
    }
    found.append(.init(executable: home.appendingPathComponent(".local/bin/mika").path))
    var seen = Set<String>()
    return found.filter { $0.trustedCandidate && seen.insert($0.executable).inserted }
  }
}
