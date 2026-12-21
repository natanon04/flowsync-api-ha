#!/usr/bin/env ruby
# Compare the installed release manifest with a candidate before publishing.
require "yaml"

abort "Usage: ruby #{File.basename(__FILE__)} RELEASED_CONFIG CANDIDATE_CONFIG" unless ARGV.length == 2

def load_manifest(path)
  manifest = YAML.safe_load_file(path)
  unless manifest.is_a?(Hash) && manifest["slug"].is_a?(String) &&
         manifest["options"].is_a?(Hash) && manifest["schema"].is_a?(Hash)
    abort "Invalid FlowSync add-on manifest: #{path}"
  end
  manifest
end

released, candidate = ARGV.map { |path| load_manifest(path) }
failures = []
unless released["slug"] == candidate["slug"]
  failures << "Add-on slug changed; Home Assistant will not treat it as the same installation."
end

released["schema"].each do |key, old_type|
  unless candidate["schema"].key?(key) && candidate["options"].key?(key)
    failures << "Existing option removed: #{key}"
    next
  end
  unless candidate["schema"][key] == old_type
    failures << "Existing option schema changed: #{key}; review and test a migration before release."
  end
end

candidate["schema"].each do |key, type|
  next if released["schema"].key?(key) || candidate["options"].key?(key) || type.to_s.end_with?("?")

  failures << "New required option has no default: #{key}"
end

unless failures.empty?
  warn failures.join("\n")
  exit 1
end

puts "FlowSync add-on slug and existing option schema are compatible."
