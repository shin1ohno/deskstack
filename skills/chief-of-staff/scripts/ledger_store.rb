# frozen_string_literal: true

require "json"

# The Ruby twin of ledger_store.py (ledger design, step M2) for board.rb: the same file
# layout under the ledger root, and the same backend selection through <root>/config.json. An absent
# config means "files"; any other backend, an unreadable file or one that is not a JSON object raises
# ConfigError with the message ledger_store.py gives for the same file. Reading discipline (no symlink,
# no FIFO, size limits) stays with the caller; this module only knows where each record lives.
module LedgerStore
  DEFAULT_ROOT = "~/.local/state/chief-of-staff"
  CONFIG_NAME = "config.json"
  BACKENDS = %w[files].freeze

  class ConfigError < StandardError; end

  module_function

  # The ledger root: dir, else $COS_STATE_DIR, else ~/.local/state/chief-of-staff (not resolved).
  def default_root(dir = nil)
    File.expand_path(dir || ENV["COS_STATE_DIR"] || DEFAULT_ROOT)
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
