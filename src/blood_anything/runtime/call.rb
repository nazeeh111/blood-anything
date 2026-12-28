# Run a positional batch against the recorded Ruby source in a fresh process.
require "bigdecimal"
require "digest/sha2"
require "json"

module RubyCaller
  module_function

  def key_count(value)
    case value
    when Hash
      value.size + value.values.sum { |child| key_count(child) }
    when Array
      value.sum { |child| key_count(child) }
    else 0
    end
  end

  def decode(raw)
    # Some JSON extensions collapse keys before calling the object builder.
    # Count member names in the valid wire text and in the decoded tree. Match
    # whole quoted tokens so a colon inside a string cannot introduce a name.
    value = JSON.parse(raw, decimal_class: BigDecimal)
    keys = 0
    raw.scan(/"(?:[^"\\]++|\\.)*+"\s*(:?)/) { |colon| keys += 1 if colon.first == ":" }
    raise "duplicate JSON key" unless keys == key_count(value)
    value
  end

  def scalar(kind, value, input: false)
    case kind
    when "bool"
      return value if value.equal?(true) || value.equal?(false)
    when "i32"
      return value if value.is_a?(Integer) && value.between?(-2**31, 2**31 - 1)
    when "f64"
      if input && value.is_a?(BigDecimal)
        number = value.to_f
        raise "number cannot round-trip through binary64" unless number.finite? && BigDecimal(number.to_s) == value
        value = number
      end
      return value.to_f if (value.is_a?(Integer) || value.is_a?(Float)) && value.abs <= 2**53 - 1
    end
    raise "expected a lossless JSON #{kind}"
  end

  def bind(spec, name, arity)
    path = File.expand_path(spec.fetch("source"), __dir__)
    unless File.extname(path) == ".rb" && File.file?(path) && !File.symlink?(path) &&
           (ARGV.length == 1 || File.expand_path(ARGV[1]) == path)
      raise "expected the recorded Ruby source"
    end
    data = File.binread(path)
    raise "original source changed, translate again" unless Digest::SHA256.hexdigest(data) == spec["source_sha256"]

    # Evaluate exactly the checked bytes, keeping top-level definitions off Object.
    # Binding an owned method also excludes inherited Kernel methods and method_missing.
    scope = Class.new
    scope.class_eval(data.force_encoding("UTF-8"), path, 1)
    method = scope.instance_method(name) if scope.method_defined?(name) || scope.private_method_defined?(name)
    raise "missing original Ruby method" unless method&.owner == scope && method.source_location&.first == path
    unless method.parameters.map(&:first) == Array.new(arity, :req)
      raise "expected a local Ruby method with #{arity} positional arguments"
    end
    method.bind(scope.allocate)
  end

  def run
    spec = decode(File.binread(File.join(__dir__, "spec.json")))
    unless ARGV[0] == "original" && ARGV.length <= 2 && spec["language"] == "ruby"
      raise "expected original Ruby mode"
    end
    # The JSON parser drops the sign of integer -0. Only scalar argument
    # positions admit numbers and the supported function names contain no '-'.
    raw = STDIN.read.gsub(/(?<=[\[,])\s*-0(?=\s*[\],])/, "-0.0")
    request = decode(raw)
    unless request.is_a?(Hash) && request.keys.sort == %w[function inputs] &&
           request["function"].is_a?(String) && spec["functions"].key?(request["function"]) &&
           request["inputs"].is_a?(Array) && !request["inputs"].empty?
      raise "expected a known function and a nonempty inputs array"
    end
    fn = spec["functions"][request["function"]]
    origin = fn["origin"].to_s.empty? ? request["function"] : fn["origin"]
    raise "invalid Ruby method name" unless /\A[a-z_][A-Za-z_0-9]*\z/.match?(origin)
    params = fn.fetch("params")
    result = fn.fetch("result")
    raise "expected a scalar Ruby signature" unless params.is_a?(Array) && %w[bool i32 f64].include?(result)
    batches = request["inputs"].map do |row|
      raise "expected a row of #{params.length} arguments" unless row.is_a?(Array) && row.length == params.length
      params.zip(row).map { |kind, arg| scalar(kind, arg, input: true) }
    end
    fn_call = bind(spec, origin, params.length)
    values = batches.map do |args|
      value = scalar(result, fn_call.call(*args))
      # Integer-valued floats share the JSON integer representation except -0.0.
      if value.is_a?(Float) && value == value.to_i && !(value.zero? && (1.0 / value).negative?)
        value.to_i
      else
        value
      end
    end
    puts JSON.generate(values)
  end
end

begin
  RubyCaller.run
rescue JSON::ParserError
  abort "expected valid JSON"
end
