# frozen_string_literal: true

require "json"

# The Ruby twin of ledger_store.py (ledger design, step M2) for board.rb: the same file
# layout under the ledger root, and the same backend selection through <root>/config.json. An absent
# config means "files"; any other backend, an unreadable file or one that is not a JSON object raises
# ConfigError with the message ledger_store.py gives for the same file. Reading discipline (no symlink,
# no FIFO, size limits) stays with the caller; this module only knows where each record lives.
module LedgerStore
  LEDGER_ROOT = "~/.local/state/deskstack/ledger" # ledger_store.py's LEDGER_ROOT and LEGACY_ROOT (plan 4.4)
  LEGACY_ROOT = "~/.local/state/chief-of-staff"
  CLIENT_CONFIG = "~/.config/cos-ledger/config.json"
  CONFIG_NAME = "config.json"
  BACKENDS = %w[files].freeze
  UNSET = [nil, false, "", 0, [], {}].freeze # the values ledger_store.py reads as no "ledger_root" (Python falsy)

  class ConfigError < StandardError; end

  module_function

  # The ledger root: dir, else $COS_STATE_DIR, else the client config's "ledger_root", else located_root (not
  # resolved). Like ledger_store.default_root, a host whose two default places are two ledgers raises ConfigError.
  def default_root(dir = nil, env = ENV)
    located = located_root
    return File.expand_path(dir) if dir
    return File.expand_path(env["COS_STATE_DIR"]) if env["COS_STATE_DIR"]

    File.expand_path(named_root(client_config(env)) || located)
  end

  # ledger_store.located_root: LEDGER_ROOT when it is there, else LEGACY_ROOT when it is there, else LEDGER_ROOT (not
  # resolved). ConfigError when the two are different directories or one is not a directory or a link to one.
  def located_root
    found = [LEDGER_ROOT, LEGACY_ROOT].map { |name| File.expand_path(name) }.select do |place|
      next false unless File.symlink?(place) || File.exist?(place)
      raise ConfigError, "ledger root #{place} is neither a directory nor a link to one" unless File.directory?(place)

      true
    end
    if found.map { |place| File.realpath(place) }.uniq.size > 1
      raise ConfigError, "two ledger roots: #{LEDGER_ROOT} and #{LEGACY_ROOT} are different directories; keep one " \
                         "and make the other a link to it (ledger_move.py --check shows the state)"
    end
    found.first || File.expand_path(LEDGER_ROOT)
  end

  # The ledger root a client config names: its "ledger_root", else located_root (not resolved).
  def ledger_root_of(config)
    File.expand_path(named_root(config) || located_root)
  end

  # A config's "ledger_root" as ledger_store.py reads it: nil when unset, the path otherwise.
  def named_root(config)
    named = config && config["ledger_root"]
    return nil if UNSET.include?(named)
    raise ConfigError, "ledger client config: \"ledger_root\" is a path string, not #{JSON.generate(named)}" \
      unless named.is_a?(String)

    named
  end

  # The client config ($COS_LEDGER_CONFIG, else CLIENT_CONFIG) as a Hash; nil when absent, ConfigError when it
  # cannot be read or is not a JSON object (ledger_store.read_client_config without its boundary checks).
  def client_config(env = ENV)
    path = File.expand_path(env["COS_LEDGER_CONFIG"].to_s.empty? ? CLIENT_CONFIG : env["COS_LEDGER_CONFIG"])
    begin
      raw = File.binread(path)
    rescue Errno::ENOENT, Errno::ENOTDIR
      return nil
    rescue SystemCallError => e
      raise ConfigError, "ledger client config #{path} cannot be read: #{e.class.name.split('::').last}"
    end
    begin
      config = JSON.parse(raw.force_encoding("UTF-8"))
    rescue JSON::ParserError
      raise ConfigError, "ledger client config #{path} is not valid JSON"
    end
    raise ConfigError, "ledger client config #{path} must be a JSON object" unless config.is_a?(Hash)

    config
  end

  def read_config(root)
    path = File.join(root, CONFIG_NAME)
    begin
      raw = File.binread(path)
    rescue Errno::ENOENT, Errno::ENOTDIR
      return { "backend" => "files" }
    rescue SystemCallError => e
      raise ConfigError, "ledger config #{path} cannot be read: #{e.class.name.split('::').last}"
    end
    begin
      config = JSON.parse(raw.force_encoding("UTF-8"))
    rescue JSON::ParserError
      raise ConfigError, "ledger config #{path} is not valid JSON"
    end
    raise ConfigError, "ledger config #{path} must be a JSON object" unless config.is_a?(Hash)

    backend = config["backend"]
    unless BACKENDS.include?(backend)
      raise ConfigError, "ledger backend #{JSON.generate(backend)} in #{path} is not supported yet; only \"files\" is"
    end

    config
  end

  # The store for root, as <root>/config.json selects.
  def open(root)
    read_config(root)
    FileStore.new(root)
  end

  # Today's file ledger under one root directory (the layout ledger_store.py documents).
  class FileStore
    attr_reader :root

    def initialize(root)
      @root = root
    end

    # Every entry directly under the root, task or not, unsorted; [] when the root cannot be listed.
    def task_names
      Dir.children(@root)
    rescue SystemCallError
      []
    end

    def task_files(name)
      TaskFiles.new(File.join(@root, name))
    end

    # A file directly under the root that is not a task (worker-spaces.json).
    def root_file(name)
      File.join(@root, name)
    end
  end

  # Where one task's record and its per-attempt files live.
  class TaskFiles
    attr_reader :dir

    def initialize(dir)
      @dir = dir
    end

    def record
      File.join(@dir, "task.json")
    end

    def inbox_boxes
      [File.join(@dir, "inbox"), File.join(@dir, "inbox", "read")]
    end

    def state(number)
      File.join(@dir, "state-#{number}.json")
    end

    def digest(number)
      File.join(@dir, "digest-#{number}.json")
    end

    def events(number)
      File.join(@dir, "events-#{number}.jsonl")
    end

    def checklist(number)
      File.join(@dir, "checklist-#{number}.json")
    end

    def envelope(number)
      File.join(@dir, "envelope-#{number}.json")
    end

    def launch_prompt(number)
      File.join(@dir, "launch-prompt-#{number}.txt")
    end
  end
end
