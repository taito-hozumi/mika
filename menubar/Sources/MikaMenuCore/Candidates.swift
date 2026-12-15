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

  // Never search PATH or the current directory. Discovery only prepares editable drafts.
  public func candidates(
    home: URL = FileManager.default.homeDirectoryForCurrentUser, app: URL = Bundle.main.bundleURL
  ) -> [Configuration] {
    guard executable.isEmpty, overrides.values.allSatisfy({ $0.isEmpty }) else { return [] }
    var found: [Configuration] = []
    let hint = home.appendingPathComponent("Library/Application Support/Mika/cli.json")
    if Self.privateItem(hint.deletingLastPathComponent(), directory: true),
      Self.privateItem(hint, directory: false),
      let data = try? Data(contentsOf: hint),
      let suggestion = try? JSONDecoder().decode(Suggestion.self, from: data)
    {
      found.append(
        .init(
          executable: suggestion.cli, overrides: suggestion.environment,
          viewOnly: suggestion.viewOnly ?? false))
    }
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
