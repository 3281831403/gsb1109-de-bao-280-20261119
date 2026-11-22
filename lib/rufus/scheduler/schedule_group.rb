
#
# A schedule group binds a cron rule and a set of source parameters into a
# single, versioned configuration.
#
# The pair is replaced as a whole. A replacement validates the new cron line
# first (an invalid line leaves the group untouched), then takes the group
# gate. Deliveries that have already been admitted keep the parameters they
# were admitted with. Deliveries still waiting in the worker queue are either
# re-bound to the new version (when the new rule covers their window) or
# cancelled. At most one execution is admitted for a given window.
#
class Rufus::Scheduler::ScheduleGroup

  EoTime = ::EtOrbi::EoTime

  Config = Struct.new(:version, :cronline, :cron, :params)
  Admission = Struct.new(
    :window, :version, :params, :admitted_at, :job_id, :seq)
  Cancellation = Struct.new(
    :window, :version, :reason, :cancelled_at, :queue_position, :queue_size,
    :claimed, :queued_at)
  Supersession = Struct.new(
    :window, :from_version, :to_version, :at, :queue_position)
  Completion = Struct.new(:window, :version, :admitted_at, :completed_at)

  #
  # A queued delivery. It is a Job so that it can be pushed to the scheduler
  # work queue, but it is never inserted in the scheduler job array. It has no
  # next time of its own: the group ticks provide the windows.
  #
  class Delivery < Rufus::Scheduler::Job

    attr_reader :group
    attr_reader :window
    attr_reader :version
    attr_reader :params
    attr_reader :seq
    attr_reader :queued_at
    attr_reader :admitted_at
    attr_reader :started_at
    attr_reader :completed_at
    attr_reader :cancelled_at
    attr_reader :claimed_at

    attr_writer :version
    attr_writer :params
    attr_writer :admitted_at
    attr_writer :started_at
    attr_writer :completed_at
    attr_writer :cancelled_at
    attr_writer :claimed_at
    attr_writer :seq

    def initialize(group, window, version)

      @group = group
      @window = window
      @version = version
      @params = nil
      @seq = nil
      @queued_at = EoTime.now
      @claimed_at = nil
      @admitted_at = nil
      @started_at = nil
      @completed_at = nil
      @cancelled_at = nil

      super(
        group.scheduler,
        window,
        { :schedule_group => group.name },
        group.handler)
    end

    alias config_version version

    def cancelled?

      !! @cancelled_at
    end

    def cancel!(reason=nil)

      @cancelled_at ||= EoTime.now
      unschedule if @unscheduled_at.nil?
      @cancelled_at
    end

    #
    # Called by the worker once it has claimed this delivery, outside of the
    # group gate.
    #
    def run_before_claim

      @claimed_at ||= EoTime.now
      @group.run_before_claim(self)
    end

    #
    # Queue -> running transition. Admission (inside the group gate) decides
    # whether this delivery still runs and with which whole parameter set.
    #
    def trigger_now(time)

      @group.run_before_admission(self)

      unless @group.admit(self)
        clear_thread_state
        return false
      end

      @started_at = EoTime.now

      super

    ensure

      if @started_at
        @completed_at = EoTime.now
        @group.delivery_completed(self)
      end
    end

    def determine_id

      "sgd_#{@group.name}_#{@window.to_f}_#{object_id}"
    end

    protected

    def clear_thread_state

      ct = Thread.current
      ct[:rufus_scheduler_job] = nil
      ct[:rufus_scheduler_time] = nil
      ct[:rufus_scheduler_timeout] = nil
    end

    def set_next_time(trigger_time, is_post=false, now=nil); end
    def post_trigger(time); end
    def check_frequency; end

    def do_trigger(time); trigger_now(time); end
  end

  attr_reader :scheduler
  attr_reader :name

  def initialize(scheduler, name, cronline, cron, params, handler)
    @scheduler = scheduler
    @name = name
    @handler = handler

    @gate = Mutex.new

    @version = 1
    @config =
      Config.new(1, cron, cron_string(cronline, cron), deep_dup(params))

    @pending = []          # queued or claimed, not admitted yet
    @admissions = []       # one entry per admitted window
    @cancellations = []
    @supersessions = []
    @completions = []

    # window key => [ version, admission ], the single valid execution
    @admitted_windows = {}
    # window key => latest cancellation
    @cancelled_windows = {}
    # window key => latest supersession
    @superseded_windows = {}
    @seq = 0

    @created_at = EoTime.now
    @installed_at = @created_at

    @before_admission = nil
    @before_claim = nil

    @armed_next_window = nil

    arm_tick(1, @config.cronline)
  end

  def handler

    @handler
  end

  def version

    @gate.synchronize { @version }
  end
  alias config_version version

  def cron

    @gate.synchronize { @config.cron }
  end
  alias cronline cron

  def params

    @gate.synchronize { deep_dup(@config.params) }
  end

  def config

    @gate.synchronize { deep_dup(@config.to_h) }
  end

  #
  # Registers a block called by the worker just before the admission gate is
  # taken. Meant for deterministic interleaving in tests and diagnostics.
  #
  def before_admission(&block)

    @before_admission = block
  end
  alias on_before_admission before_admission

  #
  # Registers a block called by the worker right after a delivery has been
  # popped from the work queue and before it is admitted. It runs outside of
  # the group gate, so a swap can happen there. Meant for deterministic
  # interleaving in tests and diagnostics.
  #
  def before_claim(&block)

    @before_claim = block
  end
  alias before_start before_claim
  alias on_before_claim before_claim

  #
  # Enqueues (or reuses) the delivery for the given window under the current
  # configuration.
  #
  def emit(window)

    window = EoTime.make(window)
    @gate.synchronize { emit_locked(window, @version) }
  end

  #
  # Called by the scheduler loop. When the armed window is due, it enqueues
  # the delivery for that window and arms the following one.
  #
  # The window is the planned one, not the loop's "now": a late loop still
  # emits (and attributes) the planned window.
  #
  def tick_due(now=EoTime.now)

    now = EoTime.make(now)

    @gate.synchronize do
      due = due_window_locked(now)

      next nil unless due

      @armed_next_window = nil
      delivery = nil

      begin
        delivery = emit_locked(due, @version)
      ensure
        arm_tick(@version, @config.cronline)
      end

      delivery
    end
  end

  #
  # Replaces the cron rule and the source parameters as one unit.
  #
  # Accepts a Hash (or a Hash-like positional argument) with :cron (or
  # :cronline) and :params (or :source). Raises ArgumentError and leaves the
  # group untouched when the cron line does not parse.
  #
  def replace(opts={})

    fail Rufus::Scheduler::NotRunningError.new(
      'cannot replace, scheduler is down or shutting down'
    ) if @scheduler.down?

    opts = normalize_options(opts)

    cron = opts[:cron] || opts[:cronline] || opts[:rule]
    fail ArgumentError.new(
      "missing :cron for schedule group #{@name.inspect}"
    ) if cron.nil?

    cronline = Rufus::Scheduler.parse_cron(cron, :no_error => false)
    cron_string = cron_string(cronline, cron)

    new_params =
      opts.has_key?(:params) ? opts[:params] :
      opts.has_key?(:source) ? opts[:source] :
      params
    unless new_params.is_a?(Hash)
      fail ArgumentError.new(
        "schedule group params should be a Hash, got #{new_params.class}"
      )
    end

    @gate.synchronize do

      now = EoTime.now
      old_version = @version
      new_version = old_version + 1

      # the window the old rule had armed and that is already due: the loop
      # may not have emitted it yet, so carry it over to the new version
      carry = due_window_locked(now)

      @version = new_version
      @config =
        Config.new(new_version, cronline, cron_string, deep_dup(new_params))
      @installed_at = now

      rework_pending_locked(new_version, cronline, now)

      if carry
        emit_locked(carry, new_version) if cronline.match?(carry)
      end

      arm_tick(new_version, cronline)
    end

    self
  end

  #
  # Returns { :window, :state, :version, :params, ... } for the given window.
  # The version is the configuration version that owns the window's valid
  # execution.
  #
  def attribution(window)

    window = EoTime.make(window)
    @gate.synchronize { attribution_locked(window) }
  end

  #
  # Returns the group's queue, admission, cancellation and supersession
  # records. When a window is given, an :attribution entry is added.
  #
  def report(window=nil)

    @gate.synchronize do

      h = {
        :name => @name,
        :version => @version,
        :cron => @config.cron,
        :params => deep_dup(@config.params),
        :created_at => @created_at,
        :installed_at => @installed_at,
        :next_window => @armed_next_window,
        :pending => @pending.map { |d| delivery_summary_locked(d) },
        :admissions => @admissions.map(&:to_h),
        :cancellations => @cancellations.map(&:to_h),
        :supersessions => @supersessions.map(&:to_h),
        :completions => @completions.map(&:to_h)
      }

      h[:attribution] = attribution_locked(EoTime.make(window)) if window

      h
    end
  end

  #
  # The next window the single armed tick will use (nil when no tick could be
  # armed).
  #
  def next_window

    @gate.synchronize { @armed_next_window }
  end

  #
  # Returns the next window the current rule would schedule after the given
  # time, independently of the armed tick. Useful to check that a swap moved
  # the schedule to the new rule.
  #
  def next_window_from(time)

    cronline = @gate.synchronize { @config.cronline }
    cronline.next_time(EoTime.make(time))
  end

  def pending

    @gate.synchronize { @pending.dup }
  end

  #
  # Called when the scheduler shuts down.
  #
  def shutdown

    @gate.synchronize do
      @pending.dup.each { |d| cancel_locked(d, :scheduler_shutdown) }
      @armed_next_window = nil
    end
  end

  #
  # Admission, called by Delivery#trigger_now.
  #
  def admit(delivery)

    @gate.synchronize { admit_locked(delivery) }
  end

  #
  # Cheap pre-check done by the worker right after it pops a delivery.
  #
  def claimable?(delivery)

    @gate.synchronize do
      return false if delivery.cancelled?
      return false if admission_for_window_locked(delivery.window)
      true
    end
  end

  def run_before_admission(delivery)

    hook = @before_admission
    hook.call(delivery) if hook
  rescue StandardError => err
    @scheduler.on_error(delivery, err)
  end

  def run_before_claim(delivery)

    hook = @before_claim
    hook.call(delivery) if hook
  rescue StandardError => err
    @scheduler.on_error(delivery, err)
  end

  def delivery_completed(delivery)

    @gate.synchronize do
      @completions << Completion.new(
        delivery.window,
        delivery.version,
        delivery.admitted_at,
        delivery.completed_at)
    end
  end

  protected

  #
  # The cron source as a string. Fugit::Cron#to_s would not be helpful here.
  #
  def cron_string(cronline, source)

    return source if source.is_a?(String)
    return source.original if source.respond_to?(:original)
    return cronline if cronline.is_a?(String)

    cronline.to_s
  end

  #
  # Arms the next window for the given rule.
  #
  def arm_tick(version, cronline)

    @armed_next_window = cronline.next_time(EoTime.now)
  end

  #
  # The armed window when it is already due at `now`, nil otherwise.
  #
  def due_window_locked(now)

    window = @armed_next_window

    return nil if window.nil?
    return nil if window.to_f > now.to_f

    window
  end

  def allocate_seq_locked(delivery)

    @seq += 1
    delivery.seq = @seq
  end

  def emit_locked(window, version)

    return nil unless version == @version

    key = window_key(window)
    return nil if @admitted_windows.has_key?(key)

    existing = @pending.find { |d| window_key(d.window) == key }
    return existing if existing

    delivery = Delivery.new(self, window, version)
    allocate_seq_locked(delivery)
    delivery.admitted_at = nil

    @pending << delivery

    delivery.send(:trigger_queue, window)

    delivery
  end

  def admit_locked(delivery)

    return false if delivery.cancelled?

    if admission_for_window_locked(delivery.window)
      cancel_locked(delivery, :duplicate_window)
      return false
    end

    if delivery.version != @version

      unless @config.cronline.match?(delivery.window)
        cancel_locked(delivery, :superseded_by_version)
        return false
      end
    end

    if (from = delivery.version) != @version
      s = Supersession.new(
        delivery.window, from, @version, EoTime.now, delivery.seq)
      @superseded_windows[window_key(delivery.window)] = s
      @supersessions << s
    end

    delivery.version = @version
    delivery.params = deep_dup(@config.params)
    delivery.admitted_at = EoTime.now

    @pending.delete(delivery)

    admission = Admission.new(
      delivery.window, @version, delivery.params,
      delivery.admitted_at, delivery.job_id, delivery.seq)

    @admitted_windows[window_key(delivery.window)] = [ @version, admission ]
    @admissions << admission

    true
  end

  #
  # Re-bind or cancel deliveries that are queued (or claimed) but not
  # admitted yet. The whole parameter set moves together with the version.
  #
  def rework_pending_locked(new_version, cronline, now)

    @pending.dup.each do |d|

      if cronline.match?(d.window)

        from = d.version
        d.version = new_version
        d.params = deep_dup(@config.params)

        s = Supersession.new(d.window, from, new_version, now, d.seq)
        @superseded_windows[window_key(d.window)] = s
        @supersessions << s

      else

        cancel_locked(d, :superseded_by_version)
      end
    end
  end

  def cancel_locked(delivery, reason)

    return nil if delivery.cancelled?

    version = delivery.version
    position = @pending.index(delivery)
    claimed = !! delivery.claimed_at
    at = delivery.cancel!

    @pending.delete(delivery)

    c = Cancellation.new(
      delivery.window, version, reason, at, position, @pending.size,
      claimed, delivery.queued_at)
    @cancellations << c
    @cancelled_windows[window_key(delivery.window)] = c

    c
  end

  def admission_for_window_locked(window)

    e = @admitted_windows[window_key(window)]

    e && e[1]
  end

  def attribution_locked(window)

    if (a = admission_for_window_locked(window))
      return {
        :window => window,
        :state => :admitted,
        :version => a.version,
        :params => deep_dup(a.params),
        :at => a.admitted_at
      }
    end

    if (d = @pending.find { |x| window_key(x.window) == window_key(window) })
      return {
        :window => window,
        :state => d.claimed_at ? :claimed : :queued,
        :version => d.version,
        :params => deep_dup(d.params),
        :at => d.queued_at
      }
    end

    if (c = @cancelled_windows[window_key(window)])
      return {
        :window => window,
        :state => :cancelled,
        :version => c.version,
        :reason => c.reason,
        :at => c.cancelled_at
      }
    end

    if (s = @superseded_windows[window_key(window)])
      return {
        :window => window,
        :state => :superseded,
        :version => s.to_version,
        :from_version => s.from_version,
        :at => s.at
      }
    end

    { :window => window, :state => :unknown, :version => @version }
  end

  def delivery_summary_locked(delivery)

    queued = @pending.index(delivery)

    {
      :window => delivery.window,
      :version => delivery.version,
      :params => deep_dup(delivery.params),
      :queued_at => delivery.queued_at,
      :claimed => !! delivery.claimed_at,
      :claimed_at => delivery.claimed_at,
      :position => delivery.seq,
      :pending_position => queued,
      :cancelled_at => delivery.cancelled_at
    }
  end

  def normalize_options(opts)

    case opts
    when Hash then opts
    else
      fail ArgumentError.new(
        "expected a Hash of options, got #{opts.class}")
    end
  end

  def window_key(window)

    window.to_f
  end

  def deep_dup(o)

    case o
    when Hash
      o.each_with_object({}) { |(k, v), h| h[deep_dup(k)] = deep_dup(v) }
    when Array
      o.map { |e| deep_dup(e) }
    when String
      o.dup
    else
      o
    end
  end
end
