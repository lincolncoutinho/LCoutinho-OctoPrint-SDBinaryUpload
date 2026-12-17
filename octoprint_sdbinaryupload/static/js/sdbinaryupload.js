/*
 * OctoPrint-SDBinaryUpload: top bar icon and dialog to send a file from
 * OctoPrint's storage to the printer's SD card with Marlin's binary file
 * transfer. The icon shows the progress while a transfer runs.
 */
$(function () {
  function SdBinaryUploadViewModel(parameters) {
    var self = this;

    self.files = ko.observableArray([]);
    self.selected = ko.observable();
    self.folder = ko.observable('/');
    self.name = ko.observable('');
    self.binproto2 = ko.observable(true);
    self.busy = ko.observable(false);
    self.state = ko.observable('');
    self.status = ko.observable('');
    self.percent = ko.observable(0);
    self.maxName = ko.observable(0);
    self.cancelling = ko.observable(false);
    self.autoInfo = ko.observable('');   // "Automatic transfer of ..." while (and after) an auto send

    // Top bar: "42%" next to the icon while a transfer runs
    self.navText = ko.pureComputed(function () {
      return self.cancelling() ? '...' : Math.round(self.percent()) + '%';
    });

    self.open = function () {
      self.refresh();
      $('#sdbinaryupload_dialog').modal('show');
    };

    self.cancel = function () {
      self.cancelling(true);
      OctoPrint.simpleApiCommand('sdbinaryupload', 'cancel', {}).fail(function (xhr) {
        self.cancelling(false);
        self.status('Cancel failed: ' + (xhr.responseText || xhr.statusText));
      });
    };

    self.nameTooLong = ko.pureComputed(function () {
      return self.maxName() > 0 && (self.name() || '').length > self.maxName();
    });

    self.canSend = ko.pureComputed(function () {
      return self.selected() && !self.busy() && self.binproto2() && !self.nameTooLong();
    });

    // The name defaults to the file's own name
    self.selected.subscribe(function (path) {
      self.name(path ? path.split('/').pop() : '');
    });

    function kb(size) {
      return size ? ' (' + Math.round(size / 1024) + ' KB)' : '';
    }

    self.refresh = function () {
      return OctoPrint.simpleApiGet('sdbinaryupload').done(function (data) {
        self.binproto2(data.binproto2);
        self.busy(data.busy);
        self.maxName(data.max_name_length || 0);
        if (!self.folder() || self.folder() === '/') self.folder(data.default_folder || '/');
        var keep = self.selected();
        self.files(data.files.map(function (f) {
          return { path: f.path, label: f.path + kb(f.size) };
        }));
        self.selected(keep);
      });
    };

    self.send = function () {
      self.autoInfo('');
      self.busy(true);
      self.state('progress');
      self.percent(0);
      self.status('Starting...');
      OctoPrint.simpleApiCommand('sdbinaryupload', 'send', {
        path: self.selected(),
        folder: self.folder(),
        name: self.name()
      }).done(function (data) {
        if (data && data.target) self.status('Starting: ' + data.target);   // Name after the ASCII conversion
      }).fail(function (xhr) {
        self.busy(false);
        self.state('failed');
        self.status('Not started: ' + (xhr.responseText || xhr.statusText));
      });
    };

    self.onDataUpdaterPluginMessage = function (plugin, data) {
      if (plugin !== 'sdbinaryupload') return;
      if (data.state === 'notice') {   // Auto send refused: leaves the dialog's state alone
        new PNotify({ title: 'SD Binary Upload', text: data.text, type: 'notice', hide: false });
        return;
      }
      if (data.state === 'auto') {     // Auto send started: show it in the dialog
        self.autoInfo('Automatic transfer of ' + data.path + ' to ' + data.target);
        self.busy(true);
        self.state('progress');
        self.percent(0);
        self.status('Starting...');
        var slash = data.target.lastIndexOf('/');
        self.refresh().done(function () {
          self.selected(data.path);
          self.folder(data.target.slice(0, slash) || '/');
          self.name(data.target.slice(slash + 1));
        });
        $('#sdbinaryupload_dialog').modal('show');
        return;
      }
      self.state(data.state);
      if (data.text) self.status(data.text);
      if (data.percent !== undefined) self.percent(data.percent);
      self.busy(data.state === 'progress');
      if (data.state !== 'progress') self.cancelling(false);
      if (data.state === 'done') {
        new PNotify({ title: 'SD Binary Upload', text: data.text, type: 'success' });
      } else if (data.state === 'cancelled') {
        new PNotify({ title: 'SD Binary Upload', text: data.text, type: 'info' });
      } else if (data.state === 'failed') {
        new PNotify({ title: 'SD Binary Upload', text: data.text, type: 'error', hide: false });
      }
    };

    self.onStartupComplete = function () {
      self.refresh();
    };
  }

  OCTOPRINT_VIEWMODELS.push({
    construct: SdBinaryUploadViewModel,
    dependencies: [],
    elements: ['#navbar_plugin_sdbinaryupload', '#sdbinaryupload_dialog']
  });
});
